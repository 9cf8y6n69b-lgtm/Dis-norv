import os, asyncio, secrets, subprocess, sys, signal, time, json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware
from cryptography.fernet import Fernet, InvalidToken
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from dotenv import load_dotenv

load_dotenv()
BASE = Path(__file__).resolve().parent.parent
CATALOG = json_path = BASE / "templates" / "catalog.json"
TOKEN_KEY = os.environ.get("TOKEN_ENCRYPTION_KEY", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_USER_IDS", "").split(",") if x.strip().isdigit()}
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "http://localhost:8000")
SESSION_SECRET = os.getenv("SESSION_SECRET", secrets.token_urlsafe(32))
PANEL_IMAGE = BASE / "assets" / "subscription_panel.png"
PUBLIC_SIGNUP = os.getenv("PUBLIC_SIGNUP", "false").lower() == "true"

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is required (use Render PostgreSQL).")
if not TOKEN_KEY:
    raise RuntimeError("TOKEN_ENCRYPTION_KEY is required.")

fernet = Fernet(TOKEN_KEY.encode())
pool = ConnectionPool(DATABASE_URL, kwargs={"row_factory": dict_row}, min_size=1, max_size=8)

def db_init():
    with pool.connection() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            id BIGSERIAL PRIMARY KEY,
            discord_id BIGINT UNIQUE NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS templates (
            slug TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            entrypoint TEXT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT TRUE
        );
        CREATE TABLE IF NOT EXISTS orders (
            id BIGSERIAL PRIMARY KEY,
            customer_id BIGINT NOT NULL REFERENCES customers(id),
            template_slug TEXT NOT NULL REFERENCES templates(slug),
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS setup_codes (
            code TEXT PRIMARY KEY,
            order_id BIGINT NOT NULL REFERENCES orders(id),
            used BOOLEAN NOT NULL DEFAULT FALSE,
            expires_at TIMESTAMPTZ NOT NULL DEFAULT NOW() + INTERVAL '24 hours'
        );
        CREATE TABLE IF NOT EXISTS order_terms (
            order_id BIGINT PRIMARY KEY REFERENCES orders(id),
            days INTEGER NOT NULL CHECK (days > 0)
        );
        CREATE TABLE IF NOT EXISTS instances (
            id BIGSERIAL PRIMARY KEY,
            customer_id BIGINT NOT NULL REFERENCES customers(id),
            order_id BIGINT NOT NULL REFERENCES orders(id),
            template_slug TEXT NOT NULL REFERENCES templates(slug),
            encrypted_token TEXT NOT NULL,
            guild_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'stopped',
            expires_at TIMESTAMPTZ NOT NULL,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """)
        conn.commit()

def load_catalog():
    data = json.loads(CATALOG.read_text(encoding="utf-8"))
    with pool.connection() as conn:
        for item in data:
            conn.execute("""
              INSERT INTO templates(slug,name,description,entrypoint,enabled)
              VALUES (%s,%s,%s,%s,TRUE)
              ON CONFLICT(slug) DO UPDATE SET
              name=EXCLUDED.name, description=EXCLUDED.description,
              entrypoint=EXCLUDED.entrypoint, enabled=TRUE
            """, (item["slug"], item["name"], item["description"], item["entrypoint"]))
        conn.commit()

def get_templates():
    with pool.connection() as conn:
        return conn.execute("SELECT * FROM templates WHERE enabled=TRUE ORDER BY name").fetchall()

def get_customer(discord_id, display_name=""):
    with pool.connection() as conn:
        row = conn.execute("SELECT * FROM customers WHERE discord_id=%s", (discord_id,)).fetchone()
        if row:
            return row
        return conn.execute(
            "INSERT INTO customers(discord_id,display_name) VALUES(%s,%s) RETURNING *",
            (discord_id, display_name)
        ).fetchone()

def create_order(discord_id, display_name, slug):
    with pool.connection() as conn:
        customer = get_customer(discord_id, display_name)
        return conn.execute(
            "INSERT INTO orders(customer_id,template_slug,status) VALUES(%s,%s,'paid') RETURNING *",
            (customer["id"], slug)
        ).fetchone()

def encrypt_token(token: str) -> str:
    return fernet.encrypt(token.encode()).decode()

def decrypt_token(token: str) -> str:
    return fernet.decrypt(token.encode()).decode()

def add_instance(discord_id, order_id, slug, token, guild_id, days):
    with pool.connection() as conn:
        customer = conn.execute("SELECT * FROM customers WHERE discord_id=%s", (discord_id,)).fetchone()
        return conn.execute("""
            INSERT INTO instances(customer_id,order_id,template_slug,encrypted_token,guild_id,expires_at)
            VALUES(%s,%s,%s,%s,%s,NOW() + (%s * INTERVAL '1 day')) RETURNING id
        """, (customer["id"], order_id, slug, encrypt_token(token), guild_id, days)).fetchone()["id"]

def user_instances(discord_id):
    with pool.connection() as conn:
        return conn.execute("""
          SELECT i.*, t.name AS template_name FROM instances i
          JOIN customers c ON c.id=i.customer_id
          JOIN templates t ON t.slug=i.template_slug
          WHERE c.discord_id=%s ORDER BY i.id DESC
        """, (discord_id,)).fetchall()

def all_instances():
    with pool.connection() as conn:
        return conn.execute("SELECT * FROM instances ORDER BY id").fetchall()

def update_status(instance_id, status, error=""):
    with pool.connection() as conn:
        conn.execute("UPDATE instances SET status=%s,last_error=%s WHERE id=%s",
                     (status, error[:1000], instance_id))
        conn.commit()

def remove_instance(instance_id, discord_id=None):
    with pool.connection() as conn:
        if discord_id is None:
            conn.execute("DELETE FROM instances WHERE id=%s", (instance_id,))
        else:
            conn.execute("""DELETE FROM instances i USING customers c
                WHERE i.customer_id=c.id AND i.id=%s AND c.discord_id=%s""",
                (instance_id, discord_id))
        conn.commit()

# A template must be reviewed and placed in templates/ by the shop owner.
# Never accept customer-uploaded Python files.
processes: dict[int, asyncio.subprocess.Process] = {}

async def start_instance(row):
    iid = row["id"]
    if iid in processes and processes[iid].returncode is None:
        return
    expires = row["expires_at"]
    if expires <= datetime.now(timezone.utc):
        update_status(iid, "expired")
        return
    try:
        token = decrypt_token(row["encrypted_token"])
        entry = (BASE / "templates" / row["template_slug"] / "main.py").resolve()
        allowed_root = (BASE / "templates" / row["template_slug"]).resolve()
        if allowed_root not in entry.parents or not entry.is_file():
            raise RuntimeError("Template entrypoint is missing or invalid.")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(entry),
            env={**os.environ, "BOT_TOKEN": token, "GUILD_ID": row["guild_id"]},
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE
        )
        processes[iid] = proc
        update_status(iid, "running")
        asyncio.create_task(watch_process(iid, proc))
    except (InvalidToken, Exception) as exc:
        update_status(iid, "error", str(exc))

async def watch_process(iid, proc):
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        update_status(iid, "error", (stderr or b"").decode(errors="replace")[-900:])
    else:
        update_status(iid, "stopped")

async def stop_instance(iid):
    proc = processes.get(iid)
    if proc and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=8)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
    processes.pop(iid, None)
    update_status(iid, "stopped")

async def supervisor():
    while True:
        try:
            rows = all_instances()
            live_ids = set()
            for row in rows:
                live_ids.add(row["id"])
                if row["expires_at"] <= datetime.now(timezone.utc):
                    await stop_instance(row["id"])
                    update_status(row["id"], "expired")
                elif row["status"] in ("running", "starting") and row["id"] not in processes:
                    await start_instance(row)
            for iid in list(processes):
                if iid not in live_ids:
                    await stop_instance(iid)
        except Exception as exc:
            print("Supervisor error:", exc)
        await asyncio.sleep(15)

app = FastAPI(title="Modark Hosting")
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, https_only=os.getenv("COOKIE_HTTPS_ONLY","true").lower()=="true")

@app.on_event("startup")
async def startup():
    db_init()
    load_catalog()
    asyncio.create_task(supervisor())
    if DISCORD_TOKEN:
        manager.add_view(PanelView())
        asyncio.create_task(manager.start(DISCORD_TOKEN))

def page(title, body):
    return HTMLResponse(f"""<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>{title}</title><style>
    body{{font-family:system-ui;background:#10131b;color:#f4f5f7;max-width:850px;margin:35px auto;padding:0 18px}}
    .card{{background:#1b2130;padding:20px;border-radius:14px;margin:14px 0}}
    input,select,button{{box-sizing:border-box;width:100%;padding:12px;margin:7px 0;border-radius:8px;border:1px solid #47516a;background:#111827;color:white}}
    button{{background:#5865f2;border:0;font-weight:bold;cursor:pointer}}
    a{{color:#aab4ff}} small{{color:#b8c0d0}} .warn{{color:#ffc66d}}
    </style><h1>Modark Hosting</h1>{body}</html>""")

@app.get("/", response_class=HTMLResponse)
async def home():
    return page("Modark Hosting", """
    <div class="card"><h2>لوحة استضافة بوتات Discord</h2>
    <p>هذه لوحة تشغيل تجريبية للعملاء الذين استلموا رابط إعداد خاصاً من الإدارة.</p>
    <p class="warn">لا تدخل توكن البوت إلا على رابط HTTPS الرسمي الخاص بمتجرك.</p>
    <p><a href="/setup">إعداد بوت</a> · <a href="/health">حالة الخدمة</a></p></div>
    """)

@app.get("/setup", response_class=HTMLResponse)
async def setup_form(request: Request, key: str = ""):
    if not key or len(key) < 24:
        raise HTTPException(403, "رابط الإعداد غير صالح. اطلب رابطاً جديداً من الإدارة.")
    request.session["setup_key"] = key
    with pool.connection() as conn:
        order = conn.execute("SELECT * FROM orders WHERE setup_key=%s AND status='paid'", (key,)).fetchone() if False else None
    # MVP: one-time setup codes are stored in signed session after admin generated them.
    body = f"""
    <div class="card"><h2>إعداد بوتك</h2>
    <form method="post" action="/setup">
    <input type="hidden" name="key" value="{key}">
    <label>توكن البوت (يُخزّن مشفراً)</label><input name="token" type="password" required autocomplete="off">
    <label>معرّف السيرفر (Guild ID)</label><input name="guild_id" required pattern="[0-9]+">
    <button>حفظ وتشغيل</button></form>
    <small>لا ترسل التوكن في Discord ولا تشاركه مع أي شخص.</small></div>"""
    return page("إعداد بوت", body)

@app.post("/setup")
async def setup_submit(key: str = Form(...), token: str = Form(...), guild_id: str = Form(...)):
    if len(key) < 24 or not token.strip() or not guild_id.isdigit():
        raise HTTPException(400, "البيانات غير صحيحة.")
    # Setup code validation is implemented through setup_codes table below.
    with pool.connection() as conn:
        code = conn.execute("""
          SELECT o.*, c.discord_id FROM setup_codes s
          JOIN orders o ON o.id=s.order_id
          JOIN customers c ON c.id=o.customer_id
          WHERE s.code=%s AND s.used=FALSE AND s.expires_at>NOW()
        """, (key,)).fetchone()
        if not code:
            raise HTTPException(403, "رابط الإعداد منتهي أو مستخدم.")
        template = conn.execute("SELECT * FROM templates WHERE slug=%s AND enabled=TRUE",
                                (code["template_slug"],)).fetchone()
        if not template:
            raise HTTPException(404, "قالب البوت غير متاح.")
        days = conn.execute("SELECT days FROM order_terms WHERE order_id=%s", (code["id"],)).fetchone()
        duration = days["days"] if days else 30
        conn.execute("UPDATE setup_codes SET used=TRUE WHERE code=%s", (key,))
        conn.commit()
    iid = add_instance(code["discord_id"], code["id"], code["template_slug"], token, guild_id, duration)
    update_status(iid, "starting")
    return RedirectResponse("/success", status_code=303)

@app.get("/success", response_class=HTMLResponse)
async def success():
    return page("تم", '<div class="card"><h2>تم حفظ الإعدادات</h2><p>سيبدأ تشغيل البوت خلال لحظات.</p></div>')

@app.get("/health")
async def health():
    return {"ok": True, "service": "modark-hosting"}

@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    if not request.session.get("admin"):
        return page("الإدارة", """
        <div class="card"><h2>دخول الإدارة</h2><form method="post" action="/admin/login">
        <input name="password" type="password" placeholder="كلمة مرور لوحة الإدارة" required>
        <button>دخول</button></form></div>""")
    rows = all_instances()
    body = '<div class="card"><h2>النسخ المستضافة</h2>'
    for r in rows:
        body += f'<p>#{r["id"]} · {r["template_slug"]} · {r["status"]} · ينتهي {r["expires_at"]}</p>'
    body += '</div><div class="card"><h2>الطلبات</h2><p>إنشاء الطلبات يتم من أوامر Discord الإدارية.</p></div>'
    return page("الإدارة", body)

@app.post("/admin/login")
async def admin_login(request: Request, password: str = Form(...)):
    if password != os.getenv("ADMIN_PANEL_PASSWORD", "") or not password:
        raise HTTPException(401, "كلمة المرور غير صحيحة.")
    request.session["admin"] = True
    return RedirectResponse("/admin", status_code=303)

@app.get("/my", response_class=HTMLResponse)
async def my_page():
    return page("اشتراكاتي", """
    <div class="card"><h2>إدارة الاشتراك</h2>
    <p>استخدم أمر <b>/mybots</b> داخل Discord لعرض بوتاتك والتحكم بها.</p>
    </div>""")

# Discord administration bot
intents = discord.Intents.default()
manager = commands.Bot(command_prefix="!", intents=intents)

class TemplateSelect(discord.ui.Select):
    def __init__(self, customer: discord.Member, days: int):
        self.customer = customer
        self.days = days
        options = [discord.SelectOption(label=x["name"][:100], value=x["slug"],
                   description=x["description"][:100]) for x in get_templates()[:25]]
        super().__init__(placeholder="اختر قالب البوت الذي اشتراه العميل", options=options)
    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id not in ADMIN_IDS:
            return await interaction.response.send_message("غير مصرح.", ephemeral=True)
        order = create_order(self.customer.id, self.customer.display_name, self.values[0])
        code = secrets.token_urlsafe(32)
        with pool.connection() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS setup_codes(code TEXT PRIMARY KEY, order_id BIGINT REFERENCES orders(id), used BOOLEAN DEFAULT FALSE, expires_at TIMESTAMPTZ DEFAULT NOW()+INTERVAL '24 hours')")
            conn.execute("CREATE TABLE IF NOT EXISTS order_terms(order_id BIGINT PRIMARY KEY REFERENCES orders(id), days INTEGER NOT NULL)")
            conn.execute("INSERT INTO setup_codes(code,order_id) VALUES(%s,%s)", (code, order["id"]))
            conn.execute("INSERT INTO order_terms(order_id,days) VALUES(%s,30)", (order["id"],))
            conn.commit()
        link = f"{DASHBOARD_URL.rstrip('/')}/setup?key={code}"
        try:
            await self.customer.send(f"تم تأكيد طلبك! لإعداد بوتك افتح الرابط الآمن:\n{link}")
            await interaction.response.send_message("تم إنشاء الطلب وإرسال رابط الإعداد للعميل.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message(f"تعذر إرسال رسالة خاصة. أرسل الرابط للعميل بأمان: {link}", ephemeral=True)

class TemplateView(discord.ui.View):
    def __init__(self, customer, days):
        super().__init__(timeout=120)
        self.add_item(TemplateSelect(customer, days))

@manager.event
async def on_ready():
    try:
        synced = await manager.tree.sync()
        print(f"Manager bot online: {manager.user}; synced {len(synced)} commands")
    except Exception as exc:
        print(f"Manager command sync failed: {exc}")

@manager.tree.command(name="paid", description="تأكيد الدفع واختيار قالب بوت للعميل")
@app_commands.describe(customer="العميل الذي دفع")
async def paid(interaction: discord.Interaction, customer: discord.Member, days: app_commands.Range[int, 1, 365] = 30):
    if interaction.user.id not in ADMIN_IDS:
        return await interaction.response.send_message("هذا الأمر للإدارة فقط.", ephemeral=True)
    await interaction.response.send_message("اختر البوت الذي اشتراه العميل:", view=TemplateView(customer, days), ephemeral=True)

@manager.tree.command(name="mybots", description="عرض بوتاتك والتحكم بها")
async def mybots(interaction: discord.Interaction):
    rows = user_instances(interaction.user.id)
    if not rows:
        return await interaction.response.send_message("لا توجد بوتات مرتبطة بحسابك.", ephemeral=True)
    view = discord.ui.View(timeout=120)
    for row in rows[:5]:
        view.add_item(InstanceButton(row["id"], row["status"], interaction.user.id))
    text = "\n".join(f'#{r["id"]} — {r["template_name"]} — {r["status"]} — ينتهي {r["expires_at"].date()}' for r in rows)
    await interaction.response.send_message(text, view=view, ephemeral=True)

class InstanceButton(discord.ui.Button):
    def __init__(self, iid, status, owner):
        super().__init__(label=f"إيقاف #{iid}" if status == "running" else f"تشغيل #{iid}",
                         style=discord.ButtonStyle.danger if status == "running" else discord.ButtonStyle.success)
        self.iid, self.owner = iid, owner
    async def callback(self, interaction):
        if interaction.user.id != self.owner:
            return await interaction.response.send_message("هذا الزر ليس لك.", ephemeral=True)
        rows = user_instances(self.owner)
        row = next((x for x in rows if x["id"] == self.iid), None)
        if not row:
            return await interaction.response.send_message("النسخة غير موجودة.", ephemeral=True)
        if row["status"] == "running":
            await stop_instance(self.iid)
        else:
            update_status(self.iid, "starting")
            await start_instance(next(x for x in all_instances() if x["id"] == self.iid))
        await interaction.response.send_message("تم تنفيذ طلب التحكم.", ephemeral=True)


# ---------- لوحة التحكم بالاشتراك (صورة + زرّين) ----------
def _instances_text(rows):
    return "\n".join(
        f'#{r["id"]} — {r["template_name"]} — {r["status"]} — ينتهي {r["expires_at"].date()}'
        for r in rows)

class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)  # دائم: يستمر بعد إعادة التشغيل

    @discord.ui.button(label="اشتراكاتك", style=discord.ButtonStyle.secondary, custom_id="norv:subs")
    async def subs(self, interaction: discord.Interaction, button: discord.ui.Button):
        rows = user_instances(interaction.user.id)
        if not rows:
            return await interaction.response.send_message("لا توجد اشتراكات مرتبطة بحسابك.", ephemeral=True)
        await interaction.response.send_message(_instances_text(rows), ephemeral=True)

    @discord.ui.button(label="تعديل", style=discord.ButtonStyle.secondary, custom_id="norv:edit")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        rows = user_instances(interaction.user.id)
        if not rows:
            return await interaction.response.send_message("لا توجد اشتراكات لتعديلها.", ephemeral=True)
        view = discord.ui.View(timeout=120)
        for row in rows[:5]:
            view.add_item(InstanceButton(row["id"], row["status"], interaction.user.id))
        await interaction.response.send_message(_instances_text(rows), view=view, ephemeral=True)

@manager.tree.command(name="panel", description="إرسال لوحة التحكم بالاشتراك في هذه الروم")
async def panel(interaction: discord.Interaction):
    if interaction.user.id not in ADMIN_IDS:
        return await interaction.response.send_message("هذا الأمر للإدارة فقط.", ephemeral=True)
    await interaction.response.send_message(file=discord.File(PANEL_IMAGE), view=PanelView())

async def run_manager():
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN is required.")
    await manager.start(DISCORD_TOKEN)

async def main():
    await asyncio.gather(run_manager())

if __name__ == "__main__":
    asyncio.run(main())
