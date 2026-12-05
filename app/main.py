import os, re, asyncio, secrets, subprocess, sys, signal, time, json
import aiohttp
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
        ALTER TABLE templates ADD COLUMN IF NOT EXISTS code TEXT;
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


def pending_orders(discord_id, order_id=None):
    with pool.connection() as conn:
        return conn.execute("""
          SELECT o.id, o.template_slug, t.name AS template_name, COALESCE(ot.days,30) AS days
          FROM orders o
          JOIN customers c ON c.id=o.customer_id
          JOIN templates t ON t.slug=o.template_slug
          LEFT JOIN order_terms ot ON ot.order_id=o.id
          WHERE c.discord_id=%s AND o.status='paid'
            AND (%s::bigint IS NULL OR o.id=%s)
            AND NOT EXISTS (SELECT 1 FROM instances i WHERE i.order_id=o.id)
          ORDER BY o.id
        """, (discord_id, order_id, order_id)).fetchall()

def mark_order_active(order_id):
    with pool.connection() as conn:
        conn.execute("UPDATE orders SET status='active' WHERE id=%s", (order_id,))
        conn.commit()

async def fetch_bot_id(token: str):
    """يتحقق من التوكن عبر Discord ويرجع آيدي البوت (أو None لو التوكن خاطئ)."""
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.get("https://discord.com/api/v10/users/@me",
                                headers={"Authorization": f"Bot {token}"}) as r:
                if r.status != 200:
                    return None
                return (await r.json())["id"]
    except Exception:
        return None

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
        with pool.connection() as conn:
            t = conn.execute("SELECT code FROM templates WHERE slug=%s", (row["template_slug"],)).fetchone()
        if t and t.get("code"):
            run_dir = Path("/tmp/norv_bots") / str(iid)
            run_dir.mkdir(parents=True, exist_ok=True)
            entry = run_dir / "main.py"
            entry.write_text(t["code"], encoding="utf-8")
        else:
            entry = (BASE / "templates" / row["template_slug"] / "main.py").resolve()
            allowed_root = (BASE / "templates" / row["template_slug"]).resolve()
            if allowed_root not in entry.parents or not entry.is_file():
                raise RuntimeError("Template entrypoint is missing or invalid.")
        # بيئة نظيفة: لا نمرر أسرار الإدارة (قاعدة البيانات، مفتاح التشفير...) لكود البوت
        clean_env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONUNBUFFERED": "1",
            "BOT_TOKEN": token,
            "GUILD_ID": row["guild_id"],
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(entry),
            cwd=str(entry.parent),
            env=clean_env,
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
        with pool.connection() as conn:
            conn.execute("""INSERT INTO order_terms(order_id,days) VALUES(%s,%s)
                            ON CONFLICT (order_id) DO UPDATE SET days=EXCLUDED.days""",
                         (order["id"], self.days))
            conn.commit()
        await interaction.response.send_message(
            f"تم تفعيل اشتراك {self.customer.mention} لمدة {self.days} يوم.", ephemeral=True)
        try:
            await interaction.channel.send(
                f"{self.customer.mention} تم تأكيد طلبك ✅ اضغط «اشتراكاتك» من اللوحة لتشغيل بوتك.",
                allowed_mentions=discord.AllowedMentions(users=[self.customer]))
        except Exception as exc:
            print("Notify failed:", exc)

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

class SetupModal(discord.ui.Modal, title="إعداد بوتك"):
    token = discord.ui.TextInput(label="توكن البوت", min_length=30, max_length=120,
                                 placeholder="الصق توكن بوتك هنا")
    guild_id = discord.ui.TextInput(label="آيدي السيرفر", min_length=15, max_length=25,
                                    placeholder="مثال: 123456789012345678")

    def __init__(self, order_id: int):
        super().__init__()
        self.order_id = order_id

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        token = self.token.value.strip()
        gid = self.guild_id.value.strip()
        if not gid.isdigit():
            return await interaction.followup.send("آيدي السيرفر لازم يكون أرقام فقط.", ephemeral=True)
        orders = pending_orders(interaction.user.id, self.order_id)
        if not orders:
            return await interaction.followup.send("هذا الطلب غير متاح أو تم تشغيله من قبل.", ephemeral=True)
        order = orders[0]
        bot_id = await fetch_bot_id(token)
        if not bot_id:
            return await interaction.followup.send(
                "التوكن غير صحيح. تأكد منه في Discord Developer Portal ثم اضغط الزر وحاول مرة ثانية.",
                ephemeral=True)
        iid = add_instance(interaction.user.id, order["id"], order["template_slug"], token, gid, order["days"])
        mark_order_active(order["id"])
        update_status(iid, "starting")
        row = next(x for x in all_instances() if x["id"] == iid)
        await start_instance(row)
        invite = (f"https://discord.com/oauth2/authorize?client_id={bot_id}"
                  f"&scope=bot%20applications.commands&permissions=8")
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="دعوة البوت لسيرفرك", url=invite))
        await interaction.followup.send(
            f"تم تشغيل بوتك ✅ ({order['template_name']} — {order['days']} يوم)\n"
            "اضغط الزر بالأسفل لإضافة البوت لسيرفرك.", view=view, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        print("Setup modal error:", error)
        msg = "صار خطأ أثناء الإعداد، حاول مرة ثانية أو كلم الإدارة."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

class StartButton(discord.ui.Button):
    def __init__(self, order_id, name, owner):
        super().__init__(label=f"تشغيل البوت — {name}"[:80], style=discord.ButtonStyle.success)
        self.order_id, self.owner = order_id, owner
    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner:
            return await interaction.response.send_message("هذا الزر ليس لك.", ephemeral=True)
        await interaction.response.send_modal(SetupModal(self.order_id))

def _panel_message(uid, with_controls: bool):
    rows = user_instances(uid)
    pend = pending_orders(uid)
    if not rows and not pend:
        return None, None
    lines = []
    if pend:
        lines.append("طلبات بانتظار التشغيل:")
        lines += [f'#{p["id"]} — {p["template_name"]} — {p["days"]} يوم' for p in pend]
    if rows:
        if lines:
            lines.append("")
        lines.append("بوتاتك:")
        lines.append(_instances_text(rows))
    view = discord.ui.View(timeout=300)
    for p in pend[:5]:
        view.add_item(StartButton(p["id"], p["template_name"], uid))
    if with_controls:
        for r in rows[:5]:
            view.add_item(InstanceButton(r["id"], r["status"], uid))
    return "\n".join(lines), (view if view.children else None)

class PanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)  # دائم: يستمر بعد إعادة التشغيل

    @discord.ui.button(label="اشتراكاتك", style=discord.ButtonStyle.secondary, custom_id="norv:subs")
    async def subs(self, interaction: discord.Interaction, button: discord.ui.Button):
        text, view = _panel_message(interaction.user.id, with_controls=False)
        if not text:
            return await interaction.response.send_message("لا توجد اشتراكات مرتبطة بحسابك.", ephemeral=True)
        kw = {"view": view} if view else {}
        await interaction.response.send_message(text, ephemeral=True, **kw)

    @discord.ui.button(label="تعديل", style=discord.ButtonStyle.secondary, custom_id="norv:edit")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        text, view = _panel_message(interaction.user.id, with_controls=True)
        if not text:
            return await interaction.response.send_message("لا توجد اشتراكات لتعديلها.", ephemeral=True)
        kw = {"view": view} if view else {}
        await interaction.response.send_message(text, ephemeral=True, **kw)

@manager.tree.command(name="panel", description="إرسال لوحة التحكم بالاشتراك في هذه الروم")
async def panel(interaction: discord.Interaction):
    if interaction.user.id not in ADMIN_IDS:
        return await interaction.response.send_message("هذا الأمر للإدارة فقط.", ephemeral=True)
    if not PANEL_IMAGE.is_file():
        return await interaction.response.send_message(
            "صورة اللوحة غير موجودة على السيرفر. ارفع الملف assets/subscription_panel.png على GitHub ثم أعد النشر.",
            ephemeral=True)
    await interaction.response.defer()
    try:
        await interaction.followup.send(file=discord.File(PANEL_IMAGE), view=PanelView())
    except Exception as exc:
        print("Panel send failed:", exc)
        await interaction.followup.send(f"تعذر إرسال اللوحة: {exc}", ephemeral=True)


SLUG_RE = re.compile(r"^[a-z0-9_-]{2,40}$")

@manager.tree.command(name="addtemplate", description="إضافة أو تحديث قالب بوت (ملف .py) - للإدارة")
@app_commands.describe(slug="اسم إنجليزي قصير بدون مسافات (مثال: tickets)",
                       name="الاسم الظاهر للعملاء", description="وصف قصير",
                       file="ملف البوت (.py)")
async def addtemplate(interaction: discord.Interaction, slug: str, name: str, description: str,
                      file: discord.Attachment):
    if interaction.user.id not in ADMIN_IDS:
        return await interaction.response.send_message("هذا الأمر للإدارة فقط.", ephemeral=True)
    slug = slug.strip().lower()
    if not SLUG_RE.match(slug):
        return await interaction.response.send_message(
            "الـ slug لازم يكون حروف إنجليزية صغيرة وأرقام و - أو _ فقط (2 إلى 40).", ephemeral=True)
    if not file.filename.lower().endswith(".py") or file.size > 300_000:
        return await interaction.response.send_message("ارفع ملف .py بحجم أقل من 300KB.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        code = (await file.read()).decode("utf-8")
        compile(code, file.filename, "exec")
    except SyntaxError as exc:
        return await interaction.followup.send(f"في الملف خطأ برمجي: {exc}", ephemeral=True)
    except Exception as exc:
        return await interaction.followup.send(f"تعذر قراءة الملف: {exc}", ephemeral=True)
    with pool.connection() as conn:
        conn.execute("""
          INSERT INTO templates(slug,name,description,entrypoint,enabled,code)
          VALUES (%s,%s,%s,'main.py',TRUE,%s)
          ON CONFLICT(slug) DO UPDATE SET name=EXCLUDED.name, description=EXCLUDED.description,
            code=EXCLUDED.code, enabled=TRUE
        """, (slug, name[:100], description[:100], code))
        conn.commit()
    await interaction.followup.send(
        f"تم حفظ القالب **{name}** (`{slug}`). يظهر الحين في /paid.\n"
        "ملاحظة: الملف يقرأ التوكن من BOT_TOKEN وآيدي السيرفر من GUILD_ID.", ephemeral=True)

@manager.tree.command(name="deltemplate", description="إخفاء قالب بوت من القائمة - للإدارة")
@app_commands.describe(slug="اسم القالب (slug)")
async def deltemplate(interaction: discord.Interaction, slug: str):
    if interaction.user.id not in ADMIN_IDS:
        return await interaction.response.send_message("هذا الأمر للإدارة فقط.", ephemeral=True)
    with pool.connection() as conn:
        cur = conn.execute("UPDATE templates SET enabled=FALSE WHERE slug=%s", (slug.strip().lower(),))
        conn.commit()
    msg = "تم إخفاء القالب." if cur.rowcount else "ما لقيت قالب بهذا الاسم."
    await interaction.response.send_message(msg, ephemeral=True)

async def run_manager():
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN is required.")
    await manager.start(DISCORD_TOKEN)

async def main():
    await asyncio.gather(run_manager())

if __name__ == "__main__":
    asyncio.run(main())
