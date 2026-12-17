import asyncio
import datetime as dt
import logging
import math
import os
import random
import re
import time

import discord as d
from discord import app_commands as ac

log = logging.getLogger("BoxSMP")
LEVEL_ROLES = {}
for pair in os.getenv("LEVEL_ROLES", "").split(","):
    if pair.strip():
        threshold, role_id = map(int, pair.split(":"))
        if threshold < 1 or role_id in LEVEL_ROLES.values():
            raise ValueError("Проверь LEVEL_ROLES")
        LEVEL_ROLES[threshold] = role_id
LOG_ID = int(os.getenv("MOD_LOG_CHANNEL_ID") or 0)
IGNORE = {int(x) for x in os.getenv("XP_IGNORE_CHANNELS","").split(",") if x.strip()}

def level(xp):
    return math.isqrt(xp // 100)

def duration(s):
    match = re.fullmatch(r"([1-9][0-9]{0,4})([mhdмчд])",s.strip().lower())
    if not match:
        raise ValueError("Примеры срока — 30m, 2h, 7d.")
    value, unit = match.groups()
    minutes = int(value) * {"m":1,"м":1,"h":60,"ч":60,"d":1440,"д":1440}[unit]
    if minutes > 40320:
        raise ValueError("Максимальный срок — 28 дней.")
    return dt.timedelta(minutes=minutes)

def points(db,uid,now):
    row=db.execute("SELECT xp,last FROM levels WHERE uid=?",(uid,)).fetchone()
    xp,last=row if row else (0,0)
    gain=random.randint(15,25) if now-last>=60 else 0
    db.execute("""INSERT INTO levels VALUES(?,?,1,?)
      ON CONFLICT(uid) DO UPDATE SET xp=excluded.xp,messages=messages+1,last=excluded.last""",
      (uid,xp+gain,now if gain else last))
    return level(xp),level(xp+gain)

def check_target(i,member):
    if member.id in (i.user.id,i.guild.owner_id) or member.bot:
        raise ValueError("Выбери другого участника. Владелец и боты защищены.")
    if i.user.id!=i.guild.owner_id and member.top_role>=i.user.top_role:
        raise ValueError("Твоя роль должна быть выше роли участника.")
    if member.top_role>=i.guild.me.top_role:
        raise ValueError("Подними роль бота выше роли участника.")

def install(bot,tree,guild,db,authorized,review,category,staff,player_role):
    if set(LEVEL_ROLES.values()) & (staff | {player_role,guild.id}):
        raise ValueError("Для уровней нужны отдельные роли")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS levels(uid INTEGER PRIMARY KEY,xp INTEGER,messages INTEGER,last INTEGER);
    CREATE TABLE IF NOT EXISTS actions(id INTEGER PRIMARY KEY, actor INTEGER,target INTEGER,
        kind TEXT,reason TEXT,created INTEGER,active INTEGER DEFAULT 1);
    CREATE INDEX IF NOT EXISTS actions_target ON actions(target,kind,active);
    """)
    def command(name,desc):
        return tree.command(name=name,description=desc,guild=guild)
    def one(sql,*args):
        return db.execute(sql,args).fetchone()
    async def start(i,permission=None,member=None):
        await i.response.defer(ephemeral=True,thinking=True)
        if i.guild_id!=guild.id:
            raise ValueError("Команда доступна только на BoxSMP.")
        if permission:
            if not authorized(i) or not getattr(i.permissions,permission):
                raise ValueError("Нужна роль сотрудника и право Discord "+permission)
            if member:
                check_target(i,member)
    async def reply(i,text):
        await i.edit_original_response(content=text,allowed_mentions=d.AllowedMentions.none())

    @tree.error
    async def error(i,exc):
        cause=getattr(exc,"original",exc)
        if isinstance(cause,ValueError):
            text=str(cause)
        elif isinstance(cause,d.Forbidden):
            text="Discord отказал в доступе. Проверь права и высоту роли бота."
        elif isinstance(cause,d.NotFound):
            text="Участник, бан или сообщение не найдено."
        else:
            log.error("Ошибка команды",exc_info=(type(cause),cause,cause.__traceback__))
            text="Проверь журнал бота и результат действия перед повтором."
        if i.response.is_done():
            await reply(i,text)
        else:
            await i.response.send_message(text,ephemeral=True)

    async def audit(i,target,kind,reason):
        cur=db.execute("INSERT INTO actions(actor,target,kind,reason,created) VALUES(?,?,?,?,?)",
                       (i.user.id,target,kind,reason,int(time.time())))
        text=f"№{cur.lastrowid} • {kind} • {target} • {reason}"
        await reply(i,text)
        ch=bot.get_channel(LOG_ID)
        if ch and ch.guild.id==guild.id:
            try:
                await ch.send(f"Сотрудник <@{i.user.id}> • {text}",allowed_mentions=d.AllowedMentions.none())
            except d.HTTPException:
                log.warning("Не удалось отправить запись в журнал Discord")

    async def roles(member):
        if not LEVEL_ROLES:
            return
        row=one("SELECT xp FROM levels WHERE uid=?",member.id)
        rank=level(row[0]) if row else 0
        for threshold,rid in LEVEL_ROLES.items():
            r=member.guild.get_role(rid)
            if not r or r.managed or r.permissions.value or r>=member.guild.me.top_role:
                log.warning("Роль уровня %s должна быть декоративной и ниже бота",rid)
                continue
            try:
                if rank>=threshold and r not in member.roles:
                    await member.add_roles(r,reason="Уровень BoxSMP")
                elif rank<threshold and r in member.roles:
                    await member.remove_roles(r,reason="Уровень BoxSMP")
            except d.HTTPException:
                log.warning("Ошибка синхронизации роли %s",rid)

    @bot.event
    async def on_message(m):
        if not m.guild or m.guild.id!=guild.id or m.author.bot or m.webhook_id:
            return
        if m.type not in (d.MessageType.default,d.MessageType.reply) or not isinstance(m.author,d.Member):
            return
        if m.channel.id in IGNORE|{review,LOG_ID} or (category and getattr(m.channel,"category_id",None)==category):
            return
        before,after=points(db,m.author.id,int(time.time()))
        if after!=before:
            await roles(m.author)
            try:
                await m.channel.send(f"⭐ {m.author.mention} достиг уровня **{after}**!")
            except d.HTTPException:
                log.warning("Нет доступа к каналу поздравлений")

    @bot.event
    async def on_member_join(member):
        if member.guild.id==guild.id and not member.bot:
            await roles(member)

    async def profile(i:d.Interaction,user:d.Member=None):
        await start(i)
        user=user or i.user
        xp,count=one("SELECT xp,messages FROM levels WHERE uid=?",user.id) or (0,0)
        n=level(xp)
        place=one("SELECT COUNT(*) FROM levels WHERE xp>?",xp)[0]+1 if xp else "—"
        progress=int(12*(xp-100*n*n)/(100*(2*n+1)))
        embed=d.Embed(title=user.display_name,color=0xeab54d,
            description=f"Уровень **{n}** • Место **{place}**\n{'▰'*progress}{'▱'*(12-progress)}\n{xp} / {100*(n+1)**2} XP • {count} сообщений")
        embed.set_thumbnail(url=user.display_avatar.url)
        if i.command.name=="profile":
            embed.add_field(name="На сервере с",value=d.utils.format_dt(user.joined_at,"D") if user.joined_at else "—")
            embed.add_field(name="Предупреждения",value=str(one("SELECT count(*) FROM actions WHERE kind='warn' AND active=1 AND target=?",user.id)[0]))
        await i.edit_original_response(embed=embed)
    for name in ("profile","rank","level"):
        command(name,"Уровень, опыт и место в рейтинге")(profile)

    @command("avatar","Показать аватар")
    async def avatar(i:d.Interaction,user:d.Member=None):
        await i.response.send_message(embed=d.Embed(color=0xeab54d).set_image(url=(user or i.user).display_avatar.url),ephemeral=True)

    async def top(i:d.Interaction,page:ac.Range[int,1,10000]=1):
        await start(i)
        start_at=(page-1)*10
        rows=db.execute("SELECT uid,xp FROM levels WHERE xp>0 ORDER BY xp DESC,uid LIMIT 10 OFFSET ?",(start_at,))
        lines=[f"**{idx}.** <@{uid}> • {level(xp)} ур. • {xp} XP" for idx,(uid,xp) in enumerate(rows,start_at+1)]
        await i.edit_original_response(embed=d.Embed(title=f"BoxSMP • Рейтинг • {page}",description="\n".join(lines) or "Здесь пока пусто.",color=0xeab54d))
    for name in ("top","leaderboard"):
        command(name,"Рейтинг по опыту")(top)

    async def xp_change(i:d.Interaction,user:d.Member,amount:ac.Range[int,0,1000000]):
        await start(i,"manage_guild")
        if user.bot:
            raise ValueError("У ботов нет уровня.")
        old=(one("SELECT xp FROM levels WHERE uid=?",user.id) or (0,))[0]
        name=i.command.name
        if name=="setlevel" and amount>10000:
            raise ValueError("Максимальный уровень 10000.")
        xp={"setlevel":100*amount**2,"addxp":old+amount,"removexp":max(0,old-amount)}[name]
        db.execute("INSERT INTO levels VALUES(?,?,0,0) ON CONFLICT(uid) DO UPDATE SET xp=excluded.xp",(user.id,xp))
        await roles(user)
        await audit(i,user.id,name,f"{old} → {xp} XP • уровень {level(xp)}")
    for name,desc in [("addxp","Добавить XP"),("removexp","Списать XP"),("setlevel","Задать уровень")]:
        command(name,desc)(xp_change)

    def reason_for(i,reason):
        return f"{i.user.id} • {reason}"[:480]

    @command("mute","Тайм-аут в Discord, например 30m, 2h или 7d")
    async def mute(i:d.Interaction,user:d.Member,time_limit:str,reason:ac.Range[str,1,350]):
        await start(i,"moderate_members",user)
        await user.timeout(duration(time_limit),reason=reason_for(i,reason))
        await audit(i,user.id,"mute",time_limit+" • "+reason)

    async def moderate(i:d.Interaction,user:d.Member,reason:ac.Range[str,1,350]):
        name=i.command.name
        await start(i,{"ban":"ban_members","kick":"kick_members"}.get(name,"moderate_members"),user)
        note=reason_for(i,reason)
        if name=="unmute":
            await user.timeout(None,reason=note)
        elif name=="ban":
            await i.guild.ban(user,delete_message_seconds=0,reason=note)
        elif name=="kick":
            await user.kick(reason=note)
        await audit(i,user.id,name,reason)
        if name=="warn":
            try:
                await user.send("BoxSMP • Предупреждение — "+reason)
            except d.HTTPException:
                await i.followup.send("Предупреждение записано. ЛС недоступны.",ephemeral=True)
    for name,desc in [("unmute","Снять тайм-аут"),("ban","Забанить в Discord"),("kick","Исключить из Discord"),("warn","Выдать предупреждение")]:
        command(name,desc)(moderate)

    @command("unban","Снять бан Discord по ID")
    async def unban(i:d.Interaction,user_id:str,reason:ac.Range[str,1,350]):
        await start(i,"ban_members")
        if not re.fullmatch("[0-9]{15,20}",user_id):
            raise ValueError("Укажи числовой Discord ID.")
        await i.guild.unban(d.Object(int(user_id)),reason=reason_for(i,reason))
        await audit(i,int(user_id),"unban",reason)

    @command("clear","Удалить последние сообщения в этом канале, кроме закреплённых")
    async def clear(i:d.Interaction,count:ac.Range[int,1,100]):
        await start(i,"manage_messages")
        if i.channel_id in (review,LOG_ID):
            raise ValueError("Канал заявок и журнал защищены от очистки.")
        deleted=await i.channel.purge(limit=count,check=lambda m:not m.pinned and not m.components)
        await audit(i,i.channel_id,"clear",f"Удалено {len(deleted)}")

    async def history(i:d.Interaction,user:d.Member,page:ac.Range[int,1,10000]=1):
        await start(i,"moderate_members")
        extra="AND kind='warn' AND active=1" if i.command.name=="warnings" else ""
        rows=db.execute(f"SELECT * FROM actions WHERE target=? {extra} ORDER BY id DESC LIMIT 5 OFFSET ?",(user.id,(page-1)*5))
        lines=[f"№{r['id']} • {r['kind']} • <@{r['actor']}> • <t:{r['created']}:d>\n{r['reason'][:250]}" for r in rows]
        await reply(i,"\n".join(lines) or "Записей нет.")
    command("warnings","Активные предупреждения")(history)
    command("history","История действий по участнику")(history)

    @command("unwarn","Снять одно предупреждение по номеру")
    async def unwarn(i:d.Interaction,user:d.Member,number:int):
        await start(i,"moderate_members",user)
        if not db.execute("UPDATE actions SET active=0 WHERE id=? AND target=? AND kind='warn' AND active=1",(number,user.id)).rowcount:
            raise ValueError("Активное предупреждение не найдено.")
        await audit(i,user.id,"unwarn",f"Снято №{number}")

    @command("whitelist","Отозвать проходку из базы Python-бота")
    async def revoke(i:d.Interaction,user:d.Member,reason:ac.Range[str,1,350]):
        await start(i,"manage_guild",user)
        row=db.execute("SELECT id,nick FROM apps WHERE uid=? AND state='accepted'",(user.id,)).fetchone()
        if not row:
            raise ValueError("Нет принятой заявки в базе этого бота.")
        class Confirm(d.ui.View):
            @d.ui.button(label="Отозвать проходку",style=d.ButtonStyle.danger)
            async def confirm(self,j,button):
                if j.user.id!=i.user.id or j.guild_id!=guild.id or not authorized(j) or not j.permissions.manage_guild:
                    return await j.response.send_message("Недостаточно прав.",ephemeral=True)
                try:
                    check_target(j,j.guild.get_member(user.id) or user)
                except ValueError as exc:
                    return await j.response.send_message(str(exc),ephemeral=True)
                await j.response.defer()
                changed=db.execute("UPDATE apps SET state='revoking',updated=0 WHERE id=? AND uid=? AND state='accepted'",(row[0],user.id)).rowcount
                self.stop()
                if not changed:
                    return await j.edit_original_response(content="Статус заявки уже изменился.",view=None)
                await audit(j,user.id,"whitelist",f"Отзыв поставлен в очередь • {reason}")
                await j.edit_original_response(view=None)
        await i.edit_original_response(content=f"Убрать {row[1]} из вайтлиста и снять роль игрока? Заявка №{row[0]}.",view=Confirm(timeout=60))
