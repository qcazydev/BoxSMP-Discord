import hashlib
import json
import struct
import os, re, sqlite3, logging, secrets, asyncio
from pathlib import Path
import discord as d
from discord.ext import tasks
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("BoxSMP")
def number(key, default=""):
    return int(os.getenv(key, default) or default)

guild = d.Object(number("GUILD_ID"))
panel = number("PANEL_CHANNEL_ID")
review = number("APPLICATIONS_CHANNEL_ID")
staff = {number("ADMIN_ROLE_ID"), number("CURATOR_ROLE_ID","0")} - {0, guild.id}
role = number("PLAYER_ROLE_ID")
category = number("TICKET_CATEGORY_ID","0")
secret = os.environ["BRIDGE_KEY"]
if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", secret):
    raise ValueError("BRIDGE_KEY должен содержать 32–128 букв, цифр, _ или -")
path = Path(os.getenv("DB_PATH","data/box.sqlite"))
path.parent.mkdir(parents=True, exist_ok=True)
db = sqlite3.connect(path, isolation_level=None)
db.row_factory = sqlite3.Row
db.executescript("""
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS apps(
 id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, nick TEXT COLLATE NOCASE,
 platform TEXT, about TEXT, why TEXT, state TEXT DEFAULT 'pending',
 msg INTEGER, moderator INTEGER, notified INTEGER DEFAULT 0, updated INTEGER DEFAULT 0);
DROP INDEX IF EXISTS one_user;
DROP INDEX IF EXISTS one_nick;
CREATE UNIQUE INDEX IF NOT EXISTS one_user ON apps(uid) WHERE state NOT IN ('rejected','revoked','cancelled');
CREATE UNIQUE INDEX IF NOT EXISTS one_nick ON apps(platform,nick) WHERE state NOT IN ('rejected','revoked','cancelled');
COMMIT;
""")
def get(sql,*args):
    return db.execute(sql,args).fetchone()

def authorized(i):
    return i.guild_id == guild.id and (i.permissions.administrator or any(r.id in staff for r in i.user.roles))

labels = dict(cancelled="Отменена",revoking="Отзыв в очереди",removed="Доступ снят",revoked="Проходка отозвана",pending="На рассмотрении", queued="Ожидает Minecraft", granted="Вайтлист подтверждён", accepted="Одобрена", rejected="Отклонена")
def theme(state):
    if state=="accepted":
        return 0x2ecc71,"🟢"
    if state in ("rejected","revoked"):
        return 0xe74c3c,"🔴"
    if state=="cancelled":
        return 0x95a5a6,"⚪"
    return 0xe3aa38,"🟡"

def styled(title,body,state):
    e=d.Embed(title=title,description=body,color=theme(state)[0],timestamp=d.utils.utcnow())
    return e.set_footer(text="BoxSMP • Система проходок")

def card(a):
    state=a["state"]
    body=(f"**Заявка №{a['id']}**\n<@{a['uid']}>\nDiscord ID: {a['uid']}\n"
          f"Платформа: {a['platform'].title()}\nНик: `{a['nick']}`\n\n"
          f"**О себе**\n{d.utils.escape_markdown(a['about'])}\n\n"
          f"**Почему BoxSMP?**\n{d.utils.escape_markdown(a['why'])}")
    e=styled("📋 Заявка на BoxSMP",body,state)
    e.add_field(name="Статус",value=f"{theme(state)[1]} {labels[state]}",inline=False)
    if state=="rejected" and note(a):
        e.add_field(name="Причина",value=note(a),inline=False)
    if a["moderator"]:
        e.add_field(name="Проверяющий",value=f"<@{a['moderator']}>",inline=False)
    return e

def notice(a):
    state=a["state"]
    title=f"Заявка №{a['id']} • {labels[state]}"
    body=f"{a['platform'].title()} Edition • **{a['nick']}**"
    if state=="accepted":
        title="Добро пожаловать на BoxSMP!"
        body=f"Твоя заявка на BoxSMP одобрена! Заходи в {a['platform'].title()} под ником **{a['nick']}**.\n\n"
        if a["platform"]=="java":
            body+="**Адрес сервера**  boxsmp.mc-join.me"
        else:
            body+="**Адрес сервера**  "+os.getenv("BEDROCK_HOST","213.171.18.167")+"\n**Порт**  "+os.getenv("BEDROCK_PORT","19239")
        body+="\n**Сайт:** https://boxsmp.ru/\n\nПриятной игры!"
    elif state=="rejected":
        if note(a):
            body+="\n\n**Причина**\n"+note(a)
        body+="\n\nТы можешь заполнить анкету заново."
    else:
        body+="\n\nПроходка отозвана. Если возникли вопросы, создай тикет в канале помощи."
    return styled(title,body,state)

class CancelApplication(d.ui.View):
    def __init__(self,row):
        super().__init__(timeout=90)
        self.owner,self.number=row["uid"],row["id"]

    @d.ui.button(label="Отменить заявку",style=d.ButtonStyle.danger)
    async def cancel(self,i,button):
        if i.guild_id!=guild.id or i.user.id!=self.owner:
            return await i.response.send_message("Это чужая заявка.",ephemeral=True)
        changed=db.execute("UPDATE apps SET state='cancelled',updated=0 WHERE id=? AND uid=? AND state='pending'",
                           (self.number,self.owner)).rowcount
        text=f"Заявка №{self.number} отменена. Можно подать новую." if changed else "Статус уже изменился. Проверь /status."
        await i.response.edit_message(content=text,view=None)
        self.stop()

class Form(d.ui.Modal,title="Заявка на BoxSMP"):
    about=d.ui.TextInput(label="Расскажи о себе",style=d.TextStyle.paragraph,max_length=600)
    why=d.ui.TextInput(label="Почему хочешь играть на BoxSMP?",style=d.TextStyle.paragraph,max_length=600)

    def __init__(self,platform):
        super().__init__(timeout=600)
        self.platform=platform
        self.nick=d.ui.TextInput(label="Ник Java" if platform=="java" else "Xbox Gamertag без префикса",min_length=3,max_length=16,row=0)
        self.about.row=1
        self.why.row=2
        self.add_item(self.nick)

    async def on_submit(self,i):
        await i.response.defer(ephemeral=True,thinking=True)
        if i.guild_id!=guild.id or i.channel_id!=panel:
            return await i.edit_original_response(content="Открой анкету в канале заявок.")
        nick=self.nick.value.strip()
        pattern=r"[a-zA-Z0-9_]{3,16}" if self.platform=="java" else r"[a-zA-Z0-9 _.-]{3,16}"
        if not re.fullmatch(pattern,nick) or not self.about.value.strip() or not self.why.value.strip():
            return await i.edit_original_response(content="Проверь ник и заполни оба поля анкеты.")
        try:
            n=db.execute("INSERT INTO apps(uid,nick,platform,about,why) VALUES(?,?,?,?,?)",
                         (i.user.id,nick,self.platform,self.about.value,self.why.value)).lastrowid
        except sqlite3.IntegrityError:
            return await i.edit_original_response(content="Этот ник или аккаунт уже зарегистрирован. Проверь /status.")
        await i.edit_original_response(content=f"Заявка №{n} сохранена. Проверить или отменить её можно через /status.")

class Platforms(d.ui.View):
    @d.ui.select(custom_id="box:platform",placeholder="Выбери редакцию",options=[
        d.SelectOption(label="Java Edition",value="java"),d.SelectOption(label="Bedrock Edition",value="bedrock")])
    async def choose(self,i,select):
        if i.guild_id==guild.id and i.channel_id==panel:
            await i.response.send_modal(Form(select.values[0]))

class Apply(d.ui.View):
    @d.ui.button(label="Подать заявку",style=d.ButtonStyle.primary,custom_id="box:apply")
    async def apply(self,i,b):
        if i.guild_id==guild.id and i.channel_id==panel:
            await i.response.send_message("Выбери редакцию Minecraft",ephemeral=True,view=Platforms(timeout=300))

db.executescript("""
CREATE TABLE IF NOT EXISTS app_notes(
 app INTEGER PRIMARY KEY, actor INTEGER NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS support_cases(
 channel INTEGER PRIMARY KEY, owner INTEGER NOT NULL, kind TEXT,
 agent INTEGER, closed_by INTEGER, feedback INTEGER UNIQUE, rating INTEGER);
""")

class Reject(d.ui.Modal,title="Отклонить заявку"):
    reason=d.ui.TextInput(label="Причина для игрока",max_length=350,style=d.TextStyle.paragraph)

    def __init__(self,msg):
        super().__init__(timeout=300)
        self.msg=msg

    async def on_submit(self,i):
        reason=self.reason.value.strip()
        if not authorized(i) or i.channel_id!=review or not reason:
            return await i.response.send_message("Проверь права и укажи причину.",ephemeral=True)
        changed=db.execute("UPDATE apps SET state='rejected',moderator=?,updated=0 WHERE msg=? AND state='pending' RETURNING id",
                           (i.user.id,self.msg)).fetchone()
        if changed:
            db.execute("INSERT OR REPLACE INTO app_notes VALUES(?,?,?)",(changed[0],i.user.id,reason))
        await i.response.send_message("Заявка отклонена." if changed else "Заявка уже обработана.",ephemeral=True)

def note(a):
    row=get("SELECT reason FROM app_notes WHERE app=?",a["id"])
    return d.utils.escape_markdown(row[0]) if row else ""

async def can_revoke(i,a,own):
    if i.guild_id!=guild.id or not a or a["state"]!="accepted":
        return False
    if own:
        return i.user.id==i.guild.owner_id==a["uid"]
    if i.channel_id!=review or not authorized(i) or not i.permissions.manage_guild:
        return False
    from community import check_target
    try:
        member=i.guild.get_member(a["uid"]) or await i.guild.fetch_member(a["uid"])
        check_target(i,member)
    except (ValueError,d.HTTPException):
        return False
    return True

class RevokeConfirm(d.ui.View):
    def __init__(self,a,actor,own):
        super().__init__(timeout=60)
        self.number,self.actor,self.own=a["id"],actor,own

    @d.ui.button(label="Подтвердить отзыв",style=d.ButtonStyle.danger)
    async def confirm(self,i,button):
        await i.response.defer()
        a=get("SELECT * FROM apps WHERE id=?",self.number)
        if i.user.id!=self.actor or not await can_revoke(i,a,self.own):
            return await i.edit_original_response(content="Нет доступа или статус уже изменился.",view=None)
        changed=db.execute("UPDATE apps SET state='revoking',updated=0 WHERE id=? AND state='accepted'",(self.number,)).rowcount
        if changed:
            db.execute("INSERT OR REPLACE INTO app_notes VALUES(?,?,?)",(self.number,self.actor,"Сброс владельцем" if self.own else "Отзыв из карточки"))
            await journal("Отзыв проходки",f"Заявка №{self.number} • сотрудник <@{self.actor}>")
        await i.edit_original_response(content="Отзыв в очереди. Жди подтверждения Minecraft." if changed else "Уже обработано.",view=None)
        self.stop()

async def confirm_revoke(i,a,own=False):
    await i.response.defer(ephemeral=True,thinking=True)
    if not await can_revoke(i,a,own):
        return await i.edit_original_response(content="Нужна одобренная заявка и права на отзыв. Владелец для себя использует /whitelist-reset.")
    await i.edit_original_response(content=f"Отозвать проходку №{a['id']} • {a['platform']} • {a['nick']}? Ник будет удалён из вайтлиста, роль игрока снята.",
                                   view=RevokeConfirm(a,i.user.id,own))

class Accepted(d.ui.View):
    @d.ui.button(label="Отозвать проходку",custom_id="box3:revoke",style=d.ButtonStyle.danger)
    async def revoke(self,i,button):
        await confirm_revoke(i,get("SELECT * FROM apps WHERE msg=?",i.message.id))

class Decide(d.ui.View):
    async def decide(self,i,state):
        await i.response.defer(ephemeral=True,thinking=True)
        if not authorized(i) or i.channel_id!=review:
            return await i.edit_original_response(content="Недостаточно прав.")
        changed=db.execute("UPDATE apps SET state=?,moderator=?,updated=0 WHERE msg=? AND state='pending'",
                           (state,i.user.id,i.message.id)).rowcount
        await i.edit_original_response(content=labels[state] if changed else "Решение уже принято или карточка устарела.")

    @d.ui.button(label="Принять",style=d.ButtonStyle.success,custom_id="box2:yes")
    async def yes(self,i,b):
        await self.decide(i,"queued")

    @d.ui.button(label="Отклонить",style=d.ButtonStyle.danger,custom_id="box2:no")
    async def no(self,i,b):
        if not authorized(i) or i.channel_id!=review:
            return await i.response.send_message("Недостаточно прав.",ephemeral=True)
        await i.response.send_modal(Reject(i.message.id))

ticket_lock=asyncio.Lock()
async def ticket_category(server):
    if not category:
        return None, "BotHost не передал TICKET_CATEGORY_ID или значение равно 0. Сохрани переменную и перезапусти бота."
    cat = server.get_channel(category)
    if cat is None:
        try:
            cat = await server.fetch_channel(category)
        except d.Forbidden:
            return None, f"Нет доступа к категории {category}. Проверь право бота видеть её."
        except (d.NotFound, d.InvalidData):
            return None, f"Категория {category} не найдена на этом сервере. Скопируй ID категории заново."
        except d.HTTPException as exc:
            return None, f"Discord не дал проверить категорию {category} (HTTP {exc.status}). Повтори позже."
    if not isinstance(cat, d.CategoryChannel):
        return None, f"ID {category} относится к <#{category}>. Скопируй ID заголовка категории, куда создавать тикеты."
    return cat, None

class Tickets(d.ui.View):
    @d.ui.button(label="Создать тикет",custom_id="box2:open",style=d.ButtonStyle.primary)
    async def create(self,i,b):
        if i.guild_id!=guild.id:
            return await i.response.send_message("Тикеты выключены.",ephemeral=True)
        await i.response.send_message("Выбери тему обращения.",view=Topic(timeout=180),ephemeral=True)

class Topic(d.ui.View):
    @d.ui.select(placeholder="Тема обращения",options=[d.SelectOption(label=t) for t in
                 ("Проблема со входом","Жалоба","Вопрос","Предложение","Другое")])
    async def choose(self,i,select):
        await i.response.defer(ephemeral=True,thinking=True)
        if i.guild_id!=guild.id:
            return await i.edit_original_response(content="Тикеты выключены.")
        try:
            async with ticket_lock:
                channel=await open_case(i,select.values[0])
        except d.HTTPException as exc:
            log.warning("Открытие тикета • HTTP %s",exc.status)
            return await i.edit_original_response(content="Не удалось оформить тикет. Проверь канал поддержки или обратись к администрации.")
        if channel:
            await i.edit_original_response(content=channel.mention)

async def open_case(i,kind):
    cat,error=await ticket_category(i.guild)
    if error:
        log.warning("Тикеты • %s",error)
        await i.edit_original_response(content="Не удалось открыть тикет. Сообщи администрации.")
        return None
    tag=f"box-ticket:{i.user.id}"
    row=get("SELECT channel FROM support_cases WHERE owner=? AND closed_by IS NULL ORDER BY channel DESC LIMIT 1",i.user.id)
    if row:
        current=i.guild.get_channel(row[0])
        if not current:
            try:
                current=await i.guild.fetch_channel(row[0])
            except d.NotFound:
                current=None
        if current and current.topic==tag and current.category_id==category:
            return current
    ch=next((c for c in cat.text_channels if c.topic==tag),None)
    if ch:
        return ch
    access=d.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True)
    perms={i.guild.default_role:d.PermissionOverwrite(view_channel=False),i.user:access,i.guild.me:access}
    for rid in staff:
        r=i.guild.get_role(rid)
        if r and not r.is_default():
            perms[r]=access
    ch=await cat.create_text_channel(f"ticket-{i.user.id}",topic=tag,overwrites=perms)
    db.execute("INSERT INTO support_cases(channel,owner,kind) VALUES(?,?,?)",(ch.id,i.user.id,kind))
    await ch.send(f"**{kind}** • {i.user.mention}\nОпиши ситуацию. Если нужна помощь со входом, укажи ник, платформу и версию игры.",view=Close(timeout=None))
    return ch

class Rating(d.ui.View):
    @d.ui.select(custom_id="box3:rate",placeholder="Оцени помощь",options=[
        d.SelectOption(label="★"*n,value=str(n)) for n in range(1,6)])
    async def rate(self,i,select):
        score=int(select.values[0])
        row=db.execute("UPDATE support_cases SET rating=? WHERE feedback=? AND owner=? AND rating IS NULL AND closed_by IS NOT NULL AND ? BETWEEN 1 AND 5 RETURNING channel",
                       (score,i.message.id,i.user.id,score)).fetchone()
        if not row:
            return await i.response.send_message("Оценка уже сохранена или недоступна.",ephemeral=True)
        await i.response.edit_message(content=f"Спасибо за оценку • {score}/5",view=None)
        await journal("Оценка поддержки",f"<#{row[0]}> • {score}/5")

def ticket_owner(i):
    if not authorized(i) or i.channel.category_id!=category:
        return None
    match=re.fullmatch(r"box-ticket:(\d+)",i.channel.topic or "")
    return int(match[1]) if match else None

class Close(d.ui.View):
    @d.ui.button(label="Взять в работу",custom_id="box3:claim",style=d.ButtonStyle.primary)
    async def claim(self,i,b):
        uid=ticket_owner(i)
        if not uid:
            return await i.response.send_message("Только для сотрудников в открытом тикете.",ephemeral=True)
        await i.response.defer(ephemeral=True,thinking=True)
        async with ticket_lock:
            db.execute("INSERT OR IGNORE INTO support_cases(channel,owner) VALUES(?,?)",(i.channel_id,uid))
            changed=db.execute("UPDATE support_cases SET agent=? WHERE channel=? AND agent IS NULL AND closed_by IS NULL",(i.user.id,i.channel_id)).rowcount
            if changed:
                await i.channel.send(f"Тикет взял в работу {i.user.mention}.")
            await i.edit_original_response(content="Тикет закреплён за тобой." if changed else "Тикет уже взят или закрыт.")

    @d.ui.button(label="Закрыть тикет",custom_id="box2:close",style=d.ButtonStyle.danger)
    async def close(self,i,b):
        uid=ticket_owner(i)
        if not uid:
            return await i.response.send_message("Закрыть тикет может сотрудник.",ephemeral=True)
        await i.response.defer(ephemeral=True,thinking=True)
        try:
            async with ticket_lock:
                db.execute("INSERT OR IGNORE INTO support_cases(channel,owner) VALUES(?,?)",(i.channel_id,uid))
                if get("SELECT closed_by FROM support_cases WHERE channel=?",i.channel_id)[0]:
                    return await i.edit_original_response(content="Тикет уже закрыт.")
                owner=i.guild.get_member(uid)
                if not owner:
                    try:
                        owner=await i.guild.fetch_member(uid)
                    except d.NotFound:
                        pass
                if owner:
                    await i.channel.set_permissions(owner,view_channel=False)
                await i.channel.edit(topic=f"closed:{uid}",name=f"closed-{uid}")
                db.execute("UPDATE support_cases SET closed_by=? WHERE channel=?",(i.user.id,i.channel_id))
            await i.edit_original_response(content="Тикет закрыт. Переписка сохранена в этом канале.")
        except d.HTTPException:
            return await i.edit_original_response(content="Проверь права на управление каналами и разрешениями. Закрытие не завершено.")
        try:
            await i.message.edit(content=f"Тикет закрыл {i.user.mention}.",view=None)
        except d.HTTPException:
            log.warning("Не удалось обновить карточку тикета %s",i.channel_id)
        if owner:
            try:
                msg=await owner.send(f"BoxSMP • Тикет №{i.channel_id} закрыт. Как тебе помощь?",view=Rating(timeout=None))
                db.execute("UPDATE support_cases SET feedback=? WHERE channel=?",(msg.id,i.channel_id))
            except d.HTTPException:
                log.info("Не удалось запросить оценку тикета %s",i.channel_id)

last_poll = None
bridge_seen = {}
bridge_ack = None

def bridge_summary():
    now = asyncio.get_running_loop().time()
    def age(when):
        return f"{int(now-when)} с назад" if when is not None else "нет с запуска бота"
    lines = ["", "**BoxBridge • связь с Minecraft**",
             "Запрос выдачи • "+age(bridge_seen.get("/queue")),
             "Запрос отзыва • "+age(bridge_seen.get("/revoke"))]
    if bridge_ack:
        n, action, when = bridge_ack
        lines.append(f"Подтверждение • №{n}, {action}, {age(when)}")
    rows = db.execute("SELECT id,state FROM apps WHERE state IN ('queued','revoking','granted','removed') ORDER BY id LIMIT 10")
    for n, state in rows:
        stage = {"queued":"ждём выдачу в Minecraft", "revoking":"ждём отзыв в Minecraft",
                 "granted":"Minecraft подтвердил, проверяется роль Discord",
                 "removed":"Minecraft подтвердил отзыв, снимается роль Discord"}[state]
        lines.append(f"№{n} • {stage}")
    return lines

async def bridge(req):
    global last_poll, bridge_ack
    if not secrets.compare_digest(req.headers.get("Authorization","").encode(),("Bearer "+secret).encode()):
        log.warning("BoxBridge • HTTP 401 • проверь key и BRIDGE_KEY")
        raise web.HTTPUnauthorized()
    if req.path in ("/queue","/revoke"):
        bridge_seen[req.path] = asyncio.get_running_loop().time()
    if req.path=="/revoke":
        rows=db.execute("SELECT id,platform,nick FROM apps WHERE state='revoking' ORDER BY id")
        return web.Response(text="\n".join(f"{r[0]}\t{r[1]}\t{r[2]}" for r in rows),headers={"Cache-Control":"no-store"})
    if req.path.startswith("/removed/"):
        result = db.execute("UPDATE apps SET state='removed',updated=0 WHERE id=? AND state='revoking'",(int(req.match_info["id"]),))
        if result.rowcount:
            bridge_ack = (int(req.match_info["id"]), "отзыв", asyncio.get_running_loop().time())
        return web.Response(text="OK")
    if req.method=="POST":
        n=int(req.match_info["id"])
        result = db.execute("UPDATE apps SET state='granted',updated=0 WHERE id=? AND state='queued'",(n,))
        if result.rowcount:
            bridge_ack = (n, "выдача", asyncio.get_running_loop().time())
        log.info("BoxBridge • POST /done/%s • обновлено записей %s",n,result.rowcount)
        return web.Response(text="OK")
    rows=list(db.execute("SELECT id,platform,nick FROM apps WHERE state='queued' ORDER BY id"))
    now = asyncio.get_running_loop().time()
    if rows or last_poll is None or now-last_poll >= 300:
        log.info("BoxBridge • GET /queue • связь есть, заявок %s",len(rows))
        last_poll = now
    return web.Response(text="\n".join(f"{r[0]}\t{r[1]}\t{r[2]}" for r in rows),headers={"Cache-Control":"no-store"})

class Bot(d.Client):
    async def setup_hook(self):
        for view in (Apply,Decide,Tickets,Close,Accepted,Rating):
            self.add_view(view(timeout=None))
        app=web.Application()
        app.router.add_get("/queue",bridge,allow_head=False)
        app.router.add_post(r"/done/{id:\d+}",bridge)
        app.router.add_get("/revoke",bridge,allow_head=False)
        app.router.add_post(r"/removed/{id:\d+}",bridge)
        self.runner=web.AppRunner(app,access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner,"0.0.0.0",number("PORT","8000")).start()
        log.info("BoxBridge • жду GET /queue от плагина")
        self.sync_task = asyncio.create_task(sync_commands())
        worker.start()
        presence.start()

    async def on_interaction(self, interaction):
        if interaction.type is d.InteractionType.application_command:
            log.info("Получена /%s • сервер %s • возраст %.2f с",
                     interaction.data.get("name"), interaction.guild_id,
                     (d.utils.utcnow()-interaction.created_at).total_seconds())

    async def on_ready(self):
        self.online_label = None
        log.info("BoxSMP подключён. ID %s",self.user.id)

bot=Bot(intents=d.Intents(guilds=True,guild_messages=True,members=True),allowed_mentions=d.AllowedMentions.none())
tree=d.app_commands.CommandTree(bot)

async def sync_commands():
    await bot.wait_until_ready()
    db.execute("CREATE TABLE IF NOT EXISTS command_sync (scope TEXT PRIMARY KEY, digest TEXT)")
    scope = f"{bot.application_id}:{guild.id}"
    data = [cmd.to_dict(tree) for cmd in tree.get_commands(guild=guild)]
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    cached = get("SELECT digest FROM command_sync WHERE scope=?", scope)
    if cached and cached[0] == digest and os.getenv("FORCE_SYNC") != "1":
        log.info("Команды без изменений • %s",len(data))
        return
    for attempt in range(3):
        try:
            commands = await tree.sync(guild=guild)
            db.execute("INSERT OR REPLACE INTO command_sync VALUES(?,?)",(scope,digest))
            log.info("Команды зарегистрированы • %s",len(commands))
            return
        except (d.HTTPException, OSError, asyncio.TimeoutError) as exc:
            log.warning("Сбой регистрации команд • %s • попытка %s",type(exc).__name__,attempt+1)
            if isinstance(exc,d.Forbidden) or attempt==2:
                return
            await asyncio.sleep(60*(attempt+1))

async def post_panel(i, name, embed, view):
    started = asyncio.get_running_loop().time()
    confirmed = False
    try:
        await i.response.send_message("Проверяю настройки…", ephemeral=True)
        confirmed = True
    except d.HTTPException as exc:
        log.warning("/%s • первый ответ HTTP %s код %s за %.2f с", name, exc.status, exc.code, asyncio.get_running_loop().time()-started)
        if exc.code != 10062:
            raise

    async def fail(reason):
        log.warning("/%s • %s", name, reason)
        if confirmed:
            await i.edit_original_response(content=reason)

    if i.guild_id != guild.id or not authorized(i):
        return await fail("Нужна роль администратора или куратора.")
    if name == "panel" and i.channel_id != panel:
        return await fail("Используй команду в канале проходок.")
    if not i.channel or not i.app_permissions.send_messages:
        return await fail("Дай боту право отправлять сообщения в этом канале.")
    if name == "tickets":
        _, error = await ticket_category(i.guild)
        if error:
            return await fail(error)
    try:
        message = await i.channel.send(embed=embed, view=view)
    except d.HTTPException as exc:
        return await fail(f"Discord отклонил публикацию (код {exc.code}). Проверь права на отправку сообщений и вставку ссылок.")
    log.info("/%s • опубликовано %s, подтверждено=%s", name, message.id, confirmed)
    if confirmed:
        try:
            await i.edit_original_response(content=f"Опубликовано • {message.jump_url}")
        except d.HTTPException as exc:
            log.warning("/%s • ошибка личного уведомления %s", name, exc.code)

@tree.command(name="panel",description="Опубликовать анкету BoxSMP",guild=guild)
async def publish(i:d.Interaction):
    embed = d.Embed(
        title="📦 Добро пожаловать на BoxSMP!",
        description=(
            "Приватное ванильное выживание с авторскими механиками.\n\n"
            "**Как получить проходку?**\n"
            "Нажми кнопку, выбери платформу и заполни анкету.\n\n"
            "**Java Edition** — никнейм из лаунчера (лицензия или offline).\n"
            "**Bedrock Edition** — Xbox Gamertag из профиля Microsoft, без префикса Floodgate.\n\n"
            "Проходка бесплатная. Не указывай личные данные."
        ),
        color=0xe3aa38,
        timestamp=d.utils.utcnow(),
    )
    embed.set_footer(text="BoxSMP • Система проходок")
    await post_panel(i, "panel", embed, Apply(timeout=None))

@tree.command(name="tickets",description="Опубликовать панель поддержки",guild=guild)
async def tickets(i:d.Interaction):
    embed = d.Embed(
        title="Поддержка BoxSMP",
        description=(
            "Нажми кнопку ниже, чтобы обратиться к администрации.\n\n"
            "Опиши проблему, жалобу, вопрос или предложение. "
            "Тикет будет виден только тебе и администрации."
        ),
        color=0xe3aa38,
    )
    embed.set_footer(text="BoxSMP • Поддержка")
    await post_panel(i, "tickets", embed, Tickets(timeout=None))

@tree.command(name="status",description="Проверить свою заявку",guild=guild)
async def status(i:d.Interaction):
    row=get("SELECT * FROM apps WHERE uid=? ORDER BY id DESC LIMIT 1",i.user.id)
    view=CancelApplication(row) if row and row["state"]=="pending" else None
    await i.response.send_message(f"№{row['id']} • {labels[row['state']]}" if row else "Заявок нет.",ephemeral=True,view=view)

async def process(a,ch):
    n=a["id"]
    if a["state"]=="removed":
        try:
            member=await ch.guild.fetch_member(a["uid"])
        except d.NotFound:
            member=None
        r=ch.guild.get_role(role)
        if member and r and r in member.roles and role not in staff and not r.permissions.administrator:
            await member.remove_roles(r,reason=f"BoxSMP #{n}")
        db.execute("UPDATE apps SET state='revoked',updated=0,notified=0 WHERE id=?",(n,))
        a=get("SELECT * FROM apps WHERE id=?",n)
    if a["state"]=="granted":
        log.info("BoxBridge • заявка %s • Minecraft подтвердил, проверяю роль Discord",n)
        member=await ch.guild.fetch_member(a["uid"])
        r=ch.guild.get_role(role)
        if not r or r.is_default() or r.permissions.administrator:
            raise ValueError("Проверь PLAYER_ROLE_ID")
        if r not in member.roles:
            await member.add_roles(r,reason=f"BoxSMP #{n}")
        db.execute("UPDATE apps SET state='accepted',updated=0 WHERE id=?",(n,))
        a=get("SELECT * FROM apps WHERE id=?",n)
    if a["state"] in ("accepted","rejected","revoked") and not a["notified"]:
        try:
            user=await bot.fetch_user(a["uid"])
            await user.send(embed=notice(a))
        except d.Forbidden:
            log.info("ЛС закрыты, заявка %s",n)
        db.execute("UPDATE apps SET notified=1 WHERE id=?",(n,))
    if not a["updated"]:
        view=Decide(timeout=None) if a["state"]=="pending" else Accepted(timeout=None) if a["state"]=="accepted" else None
        if a["msg"]:
            try:
                await ch.get_partial_message(a["msg"]).edit(embed=card(a),view=view)
            except d.NotFound:
                db.execute("UPDATE apps SET msg=NULL WHERE id=?",(n,))
                return
        else:
            msg=await ch.send(embed=card(a),view=view)
            db.execute("UPDATE apps SET msg=? WHERE id=?",(msg.id,n))
        db.execute("UPDATE apps SET updated=1 WHERE id=? AND state=?",(n,a["state"]))

@tasks.loop(seconds=8)
async def worker():
    await bot.wait_until_ready()
    ch=bot.get_channel(review)
    if not ch or ch.guild.id!=guild.id:
        log.warning("Проверь APPLICATIONS_CHANNEL_ID")
        return
    for a in db.execute("SELECT * FROM apps WHERE updated=0 OR state='granted'").fetchall():
        try:
            await process(a,ch)
        except Exception:
            log.exception("Ошибка обработки заявки %s",a["id"])


MC_HOST = os.getenv("MC_HOST") or "213.171.18.167"
MC_PORT = number("MC_PORT", "32770")

def varint(value):
    data = bytearray()
    while value >= 128:
        data.append((value & 127) | 128)
        value >>= 7
    data.append(value)
    return bytes(data)

async def read_varint(reader):
    value = 0
    for shift in range(0, 35, 7):
        byte = (await reader.readexactly(1))[0]
        value |= (byte & 127) << shift
        if byte < 128:
            return value
    raise ValueError("Invalid VarInt")

async def online_count():
    reader, writer = await asyncio.open_connection(MC_HOST, MC_PORT)
    try:
        host = MC_HOST.encode("idna")
        # Java Edition status handshake, followed by a status request.
        packet = b"\x00" + varint(0xffffffff) + varint(len(host)) + host + struct.pack(">HB", MC_PORT, 1)
        writer.write(varint(len(packet)) + packet + b"\x01\x00")
        await writer.drain()
        size = await read_varint(reader)
        if size > 2097152 or await read_varint(reader) != 0:
            raise ValueError("Invalid status packet")
        length = await read_varint(reader)
        if length + len(varint(length)) + 1 != size:
            raise ValueError("Invalid status size")
        count = json.loads(await reader.readexactly(length))["players"]["online"]
        if type(count) is not int or count < 0:
            raise ValueError("Invalid player count")
        return count
    finally:
        writer.close()

@tasks.loop(seconds=30)
async def presence():
    await bot.wait_until_ready()
    try:
        count = await asyncio.wait_for(online_count(), timeout=6)
        label = f"BoxSMP • Онлайн: {count}"
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, KeyError, TypeError) as err:
        label = "BoxSMP • Онлайн неизвестен"
        if getattr(bot, "online_label", None) != label:
            log.warning("Нет ответа Minecraft %s:%s (%s)", MC_HOST, MC_PORT, type(err).__name__)
    if getattr(bot, "online_label", None) != label:
        try:
            await bot.change_presence(activity=d.Game(name=label))
            bot.online_label = label
        except Exception:
            log.exception("Не удалось обновить статус Discord")


from community import install
install(bot,tree,guild,db,authorized,review,category,staff,role)

@tree.command(name="whitelist-reset",description="Владельцу • сбросить свою одобренную проходку",guild=guild)
async def reset_owner(i:d.Interaction):
    await confirm_revoke(i,get("SELECT * FROM apps WHERE uid=? AND state='accepted'",i.user.id),True)

@tree.command(name="appstats",description="Статистика заявок BoxSMP",guild=guild)
async def appstats(i:d.Interaction):
    if not authorized(i):
        return await i.response.send_message("Только для сотрудников.",ephemeral=True)
    counts=dict(db.execute("SELECT state,count(*) FROM apps GROUP BY state"))
    lines=[f"{label} • {counts.get(key,0)}" for key,label in labels.items() if counts.get(key) or key in ("accepted","rejected","pending")]
    lines.extend(bridge_summary())
    await i.response.send_message("**Заявок всего • "+str(sum(counts.values()))+"**\n"+"\n".join(lines),ephemeral=True)

from community import LOG_ID

async def journal(title,body):
    if not LOG_ID or LOG_ID==review:
        return
    ch=bot.get_channel(LOG_ID)
    if not isinstance(ch,d.TextChannel) or ch.guild.id!=guild.id:
        return
    if (category and ch.category_id==category) or ch.permissions_for(ch.guild.default_role).view_channel:
        log.warning("Журнал отключён: выбери закрытый канал вне категории тикетов")
        return
    if not ch.permissions_for(ch.guild.me).send_messages:
        return
    try:
        await ch.send(embed=d.Embed(title=title,description=body[:4000],timestamp=d.utils.utcnow(),color=0xe3aa38),
                      allowed_mentions=d.AllowedMentions.none())
    except d.HTTPException as exc:
        log.warning("Журнал Discord • HTTP %s",exc.status)

original_join=bot.on_member_join

@bot.event
async def on_member_join(m):
    try:
        await original_join(m)
    finally:
        if m.guild.id==guild.id and not m.bot:
            await journal("Вход на сервер",f"{m.mention} • {m.id}")

@bot.event
async def on_member_remove(m):
    if m.guild.id==guild.id and not m.bot:
        await journal("Выход с сервера",f"{m.mention} • {m.id}")

@bot.event
async def on_member_update(old,new):
    if new.guild.id!=guild.id or new.bot:
        return
    changes=[]
    if old.nick!=new.nick:
        changes.append(f"Ник • {d.utils.escape_markdown(old.display_name)} → {d.utils.escape_markdown(new.display_name)}")
    for sign,roles in [("+",set(new.roles)-set(old.roles)),("−",set(old.roles)-set(new.roles))]:
        changes.extend(f"{sign} {r.mention}" for r in roles)
    if changes:
        await journal("Изменения участника",new.mention+"\n"+"\n".join(changes))

async def message_event(event,title):
    if event.guild_id!=guild.id or event.channel_id in (LOG_ID,review):
        return
    ch=bot.get_channel(event.channel_id)
    if not isinstance(ch,d.TextChannel) or ch.guild.id!=guild.id:
        return
    if (category and ch.category_id==category) or (ch.topic or "").startswith(("box-ticket:","closed:")):
        return
    if not ch.permissions_for(ch.guild.default_role).view_channel:
        return
    msg=event.cached_message
    if msg and msg.author.bot:
        return
    author=msg.author.mention if msg else "автор неизвестен"
    await journal(title,f"{ch.mention} • {author} • ID {event.message_id}")

@bot.event
async def on_raw_message_delete(event):
    await message_event(event,"Удалено сообщение")

@bot.event
async def on_raw_message_edit(event):
    if "edited_timestamp" in event.data and event.data["edited_timestamp"]:
        await message_event(event,"Изменено сообщение")

if __name__=="__main__":
    bot.run(os.environ["DISCORD_TOKEN"],log_handler=None)

