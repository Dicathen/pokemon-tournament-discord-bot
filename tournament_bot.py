"""Private slash-command workflows for the schema-based tournament bot."""
from __future__ import annotations

import asyncio
import getpass
import io
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from replay_parser import fetch_replay, parse_replay, ReplayError
from tournament_engine import ROOT, RuleError, TournamentStore, parse_board, team_usernames, utcnow
from tournament_trades import pokemon_names, parse_trade_limit

log=logging.getLogger(__name__)
store=TournamentStore(os.getenv('TOURNAMENT_DATABASE_PATH',str(ROOT/'tournament.db')))
LOCAL_ZONE=ZoneInfo(os.getenv('TOURNAMENT_TIMEZONE','America/Chicago'))


class Cancelled(Exception):
    pass


def safe(text):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(text)))


class AnswerModal(discord.ui.Modal):
    def __init__(self,flow,question,default=''):
        super().__init__(title=question[:45],timeout=180)
        self.flow=flow
        self.answer=None
        self.field=discord.ui.TextInput(label='Your answer',style=discord.TextStyle.paragraph,
            max_length=4000,default=default[:4000] or None)
        self.add_item(self.field)

    async def on_submit(self,i):
        if i.user.id!=self.flow.user:
            await i.response.send_message('This form belongs to another user.',ephemeral=True)
            return
        await i.response.defer(ephemeral=True,thinking=True)
        self.flow.i=i
        self.answer=str(self.field).strip()
        self.stop()


class PrivateView(discord.ui.View):
    def __init__(self,flow):
        super().__init__(timeout=180)
        self.flow=flow
        self.value=None

    async def interaction_check(self,i):
        if i.user.id==self.flow.user:
            return True
        await i.response.send_message('Only the person who started this command can use it.',ephemeral=True)
        return False

    async def choose(self,i,value):
        await i.response.defer(ephemeral=True,thinking=True)
        self.flow.i=i
        self.value=value
        self.stop()


class ChoiceView(PrivateView):
    def __init__(self,flow,choices):
        super().__init__(flow)
        for label,value in choices:
            button=discord.ui.Button(label=label[:80])
            async def callback(i,v=value):
                await self.choose(i,v)
            button.callback=callback
            self.add_item(button)
        cancel=discord.ui.Button(label='Cancel',style=discord.ButtonStyle.danger)
        async def stop(i):
            await self.choose(i,'__cancel__')
        cancel.callback=stop
        self.add_item(cancel)


class Picker(PrivateView):
    def __init__(self,flow,options):
        super().__init__(flow)
        self.options=options
        self.page=0
        self.build()

    def build(self):
        self.clear_items()
        select=discord.ui.Select(placeholder=f'Choose an item (page {self.page+1})',options=[
            discord.SelectOption(label=str(label)[:100],value=str(index))
            for index,(label,value) in enumerate(self.options) if self.page*25<=index<(self.page+1)*25])
        async def selected(i):
            await self.choose(i,self.options[int(select.values[0])][1])
        select.callback=selected
        self.add_item(select)
        for label,delta in [('Previous',-1),('Next',1)]:
            button=discord.ui.Button(label=label,disabled=(self.page==0 if delta<0 else (self.page+1)*25>=len(self.options)))
            async def move(i,d=delta):
                self.page+=d
                self.build()
                await i.response.edit_message(view=self)
            button.callback=move
            self.add_item(button)
        cancel=discord.ui.Button(label='Cancel',style=discord.ButtonStyle.danger)
        async def cancelled(i):
            await self.choose(i,'__cancel__')
        cancel.callback=cancelled
        self.add_item(cancel)


class FormView(PrivateView):
    def __init__(self,flow,question,default=''):
        super().__init__(flow)
        button=discord.ui.Button(label='Enter answer',style=discord.ButtonStyle.primary)
        async def open_form(i):
            modal=AnswerModal(flow,question,default)
            await i.response.send_modal(modal)
            timed_out=await modal.wait()
            if not timed_out:
                self.value=modal.answer
                self.stop()
        button.callback=open_form
        self.add_item(button)
        cancel=discord.ui.Button(label='Cancel',style=discord.ButtonStyle.danger)
        async def cancelled(i):
            await self.choose(i,'__cancel__')
        cancel.callback=cancelled
        self.add_item(cancel)


class Flow:
    """Every prompt/answer is ephemeral. Each submitted interaction renews the token."""
    active=set()

    def __init__(self,i):
        self.i=i
        self.user=i.user.id
        self.guild=i.guild_id
        self.key=(self.guild,self.user)
        self.owned=False

    async def __aenter__(self):
        await self.i.response.defer(ephemeral=True,thinking=True)
        if self.key in self.active:
            raise RuleError('Finish or cancel your current command first.')
        self.active.add(self.key)
        self.owned=True
        return self

    async def __aexit__(self,kind,error,tb):
        if self.owned:
            self.active.discard(self.key)
        if isinstance(error,(RuleError,ReplayError,ValueError,Cancelled,TimeoutError)):
            await self.say('Command canceled.' if isinstance(error,Cancelled) else str(error) or 'The form expired. Run the command again.')
            return True
        return False

    async def say(self,text,**kwargs):
        text=str(text)
        if len(text)>1850:
            kwargs['file']=discord.File(io.BytesIO(text.encode('utf-8')),filename='details.txt')
            text='The full details are attached privately.'
        return await self.i.followup.send(safe(text),ephemeral=True,allowed_mentions=discord.AllowedMentions.none(),**kwargs)

    async def wait(self,question,view,text_cancel=True,**message_kwargs):
        message=await self.say(question,view=view,wait=True,**message_kwargs)
        try:
            timed_out=await view.wait()
        finally:
            view.stop()
            try:
                await message.edit(view=None)
            except discord.HTTPException:
                pass
        if timed_out or view.value is None:
            raise TimeoutError('The private prompt expired. Run the command again.')
        if str(view.value).casefold()=='__cancel__' or (text_cancel and str(view.value).casefold()=='cancel'):
            raise Cancelled()
        return view.value

    async def ask(self,question,default='',*,text_cancel=True,**message_kwargs):
        return await self.wait('' if 'embed' in message_kwargs else question,
            FormView(self,question,default),text_cancel=text_cancel,**message_kwargs)

    async def choose(self,question,options):
        return await self.wait(question,ChoiceView(self,options))

    async def pick(self,question,options):
        if not options:
            raise RuleError('There are no matching items to select.')
        return await self.wait(question,Picker(self,options))

    async def integer(self,question,minimum=1,maximum=365):
        while True:
            raw=await self.ask(question)
            try:
                number=int(raw)
                if minimum<=number<=maximum:
                    return number
            except ValueError:
                pass
            await self.say(f'Enter a whole number from {minimum} to {maximum}.')

    async def tournament(self,statuses=None):
        rows=store.tournaments(self.guild,statuses)
        return await self.pick('Choose a tournament.',[(f"{t['name']} ({t['status']})",t) for t in rows])


class TournamentTree(app_commands.CommandTree):
    async def interaction_check(self,i):
        if not i.guild_id:
            await i.response.send_message('Use tournament commands in a server.',ephemeral=True)
            return False
        settings=store.query('SELECT command_channel_id FROM guild_settings WHERE guild_id=?',(str(i.guild_id),))
        if settings and settings[0]['command_channel_id'] and str(i.channel_id)!=settings[0]['command_channel_id']:
            if i.command.name!='configure_channel':
                await i.response.send_message('Use the configured command channel.',ephemeral=True)
                return False
        return True

    async def on_error(self,i,error):
        original=getattr(error,'original',error)
        if isinstance(original,(RuleError,ReplayError,ValueError)):
            message=str(original)
        else:
            log.error('Command failed',exc_info=(type(original),original,original.__traceback__))
            message='The command failed. Any incomplete database transaction was rolled back. Check the bot log.'
        if i.response.is_done():
            await i.followup.send(safe(message),ephemeral=True)
        else:
            await i.response.send_message(safe(message),ephemeral=True)


class TournamentBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=commands.when_mentioned,intents=discord.Intents.default(),tree_cls=TournamentTree,
            allowed_mentions=discord.AllowedMentions.none())
        self.delivery_lock=asyncio.Lock()

    async def setup_hook(self):
        log.info('Loading tournament bot from %s',Path(__file__).resolve())
        store.initialize()
        store.expire_trades()
        for offer in store.query("SELECT trade_id FROM trades WHERE kind='player' AND status='pending'"):
            self.add_view(TradeApprovalView(offer['trade_id']))
        guild=os.getenv('DISCORD_TEST_GUILD_ID','').strip()
        if guild:
            target=discord.Object(id=int(guild))
            self.tree.copy_global_to(guild=target)
            synced=await self.tree.sync(guild=target)
            scope=f'server {target.id}'
        else:
            synced=await self.tree.sync()
            scope='global'
        log.info('Discord confirmed %s commands for %s (application %s): %s',
            len(synced),scope,self.application_id,', '.join(sorted(c.name for c in synced)))
        self.scheduler.start()

    async def on_ready(self):
        log.info('Connected as %s. Servers: %s',self.user,
            ', '.join(f'{guild.name} ({guild.id})' for guild in self.guilds) or 'none')

    async def close(self):
        self.scheduler.cancel()
        await super().close()

    @tasks.loop(seconds=10)
    async def scheduler(self):
        try:
            await asyncio.to_thread(store.tick)
            await asyncio.to_thread(store.expire_trades)
            await self.deliver()
        except Exception:
            log.exception('Scheduler iteration failed; will retry')

    @scheduler.before_loop
    async def scheduler_ready(self):
        await self.wait_until_ready()

    async def deliver(self):
        async with self.delivery_lock:
            rows=store.query('''SELECT a.*,t.guild_id,t.announcement_channel_id,t.role_id,
                g.announcement_channel_id AS configured_channel FROM announcements a
                JOIN tournaments t USING(tournament_id) LEFT JOIN guild_settings g USING(guild_id)
                WHERE a.sent_at IS NULL ORDER BY a.announcement_id LIMIT 100''')
            failed=set()
            for a in rows:
                channel_id=int(a['configured_channel'] or a['announcement_channel_id'])
                if channel_id in failed:
                    continue
                try:
                    channel=self.get_channel(channel_id) or await self.fetch_channel(channel_id)
                    content=safe(a['content'])
                    role=discord.Object(id=int(a['role_id'])) if a['role_id'] else None
                    owner=discord.Object(id=int(a['mention_user_id'])) if a['mention_user_id'] else None
                    prefix=f'<@&{role.id}> ' if role else ''
                    if owner:
                        prefix+=f'<@{owner.id}> '
                    for offset in range(0,len(content),1800):
                        await channel.send((prefix if offset==0 else '')+content[offset:offset+1800],
                            allowed_mentions=discord.AllowedMentions(roles=[role] if role else [],users=[owner] if owner else [],everyone=False))
                except discord.HTTPException:
                    log.exception('Announcement %s delivery failed',a['announcement_id'])
                    failed.add(channel_id)
                    with store.db(True) as db:
                        db.execute('UPDATE announcements SET attempts=attempts+1 WHERE announcement_id=?',(a['announcement_id'],))
                else:
                    with store.db(True) as db:
                        db.execute('UPDATE announcements SET sent_at=? WHERE announcement_id=?',(utcnow().isoformat(),a['announcement_id']))


bot=TournamentBot()


async def recap(flow,text):
    rows=store.query('SELECT announcement_channel_id FROM guild_settings WHERE guild_id=?',(str(flow.guild),))
    cid=rows[0]['announcement_channel_id'] if rows else None
    channel=(bot.get_channel(int(cid)) or await bot.fetch_channel(int(cid))) if cid else flow.i.channel
    try:
        await channel.send(safe(text),allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        await flow.say('The action succeeded, but the public recap could not be sent. Check channel permissions.')


async def select_teams(flow,registered,question):
    names={t['team_name'].casefold():t['team_id'] for t in registered}
    listing='\n'.join(safe(t['team_name']) for t in registered)
    description=f'**Available teams**\n{listing}\n\n{safe(question)}'
    while True:
        message_kwargs={}
        if len(description)>4096:
            # Discord limits embed descriptions; keep the full list attached to the same prompt.
            message_kwargs['file']=discord.File(io.BytesIO(
                '\n'.join(t['team_name'] for t in registered).encode('utf-8')),filename='available-teams.txt')
            visible=f'**Available teams**\nThe full team list is attached.\n\n{safe(question)}'
        else:
            visible=description
        text=await flow.ask(question,embed=discord.Embed(description=visible),**message_kwargs)
        values=[x.strip().casefold() for x in text.split(',')]
        if len(set(values))==len(values) and all(v in names for v in values):
            return [names[v] for v in values]
        await flow.choose('Invalid team list. Retry or cancel.',[('Retry',True)])


async def save_team_logo(logo):
    if logo.size>5_000_000:
        raise RuleError('Logo must be no larger than 5 MB.')
    data=await logo.read()
    from PIL import Image
    Image.MAX_IMAGE_PIXELS=20_000_000
    try:
        picture=Image.open(io.BytesIO(data))
        picture.load()
        picture.thumbnail((1024,1024))
        converted=io.BytesIO()
        picture.convert('RGBA').save(converted,format='PNG')
    except Exception as error:
        raise RuleError('Upload a valid PNG, JPEG or WebP image.') from error
    directory=Path(store.path).resolve().parent/'logos'
    directory.mkdir(exist_ok=True)
    key=directory/f'{uuid.uuid4().hex}.png'
    key.write_bytes(converted.getvalue())
    return str(key)


@bot.tree.command(name='add_team',description='Register a team, Discord owner, Showdown usernames and optional logo.')
async def add_team(i:discord.Interaction,member:discord.Member,logo:discord.Attachment|None=None):
    async with Flow(i) as f:
        name=await f.ask('Team name')
        showdown=await f.ask('Showdown usernames (commas or newlines)')
        key=await save_team_logo(logo) if logo else None
        try:
            store.add_team(f.guild,member.id,name,showdown,key)
        except Exception:
            if key:
                Path(key).unlink(missing_ok=True)
            raise
        await f.say(f'Registered {name}.')
        await recap(f,f'Team registered: {name}.')


@bot.tree.command(name='edit_team',description='List teams and edit a selected team’s name, owner, Showdown usernames and logo.')
async def edit_team(i:discord.Interaction,logo:discord.Attachment|None=None):
    async with Flow(i) as f:
        teams=store.teams(f.guild)
        if not teams:
            raise RuleError('There are no registered teams. Use /add_team first.')
        await f.say('Registered teams:\n'+'\n'.join(t['team_name'] for t in teams))
        while True:
            selected=await f.ask('Name of the team you want to change')
            team=next((t for t in teams if t['team_name'].casefold()==selected.strip().casefold()),None)
            if team:
                break
            await f.say('Team not found. Enter a team name from the list.')
        name=await f.ask('Team name',team['team_name'])
        while True:
            raw=await f.ask('Discord owner (mention or user ID)',team['discord_user_id'])
            match=re.fullmatch(r'(?:<@!?(\d+)>|(\d+))',raw.strip())
            if match:
                owner=str(int(match[1] or match[2]))
                if owner==team['discord_user_id']:
                    break
                member=i.guild.get_member(int(owner))
                if member is None:
                    try:
                        member=await i.guild.fetch_member(int(owner))
                    except discord.NotFound:
                        member=None
                    except discord.HTTPException:
                        raise RuleError('Could not verify the Discord owner. Please try again.') from None
                if member is not None:
                    break
            await f.say('Enter a mention or user ID for a member of this server.')
        showdown=await f.ask('Showdown usernames (commas or newlines)',', '.join(team_usernames(team)))
        options=[('Keep current logo','keep'),('Remove logo','remove')]
        if logo:
            options.append(('Use attached logo','replace'))
        action=await f.choose('Team logo. To replace it, attach an image to /edit_team when opening the command.',options)
        name,names=store._team_details(name,showdown)
        await f.choose(f"Save changes to {team['team_name']}?\nTeam name: {name}\nDiscord owner: {owner}\n"
            f"Showdown usernames: {', '.join(names)}\nLogo: {action}",[('Save changes',True)])
        key=await save_team_logo(logo) if action=='replace' else team['logo_file_key'] if action=='keep' else None
        try:
            store.update_team(f.guild,team['team_id'],owner,name,names,key,expected=team,
                actor=f.user,is_admin=is_discord_admin(f.i))
        except Exception:
            if action=='replace':
                Path(key).unlink(missing_ok=True)
            raise
        await f.say(f'Updated {name}.')
        await recap(f,f"Team updated: {team['team_name']} → {name}.")
        await bot.deliver()


def is_discord_admin(i):
    return bool(i.user.guild_permissions.administrator)


@bot.tree.command(name='delete_team',description='Delete a team you own, or any team if you are a Discord administrator.')
async def delete_team(i:discord.Interaction):
    async with Flow(i) as f:
        teams=[t for t in store.teams(f.guild) if is_discord_admin(i) or t['discord_user_id']==str(f.user)]
        if not teams:
            raise RuleError('There are no teams you can delete. Only a team owner or a Discord administrator can delete a team.')
        team=await f.pick('Which team would you like to delete?',[(f"{t['team_name']} (ID {t['team_id']})",t) for t in teams])
        await f.choose(f"Delete {team['team_name']} (ID {team['team_id']})? It will leave registration lists. "
            'Completed tournament history and its reserved name will remain. Teams in unfinished tournaments cannot be deleted.',
            [('Delete team',True)])
        deleted=store.delete_team(f.guild,team['team_id'],f.user,is_admin=is_discord_admin(f.i))
        await f.say(f"Deleted {deleted['team_name']}.")
        await recap(f,f"Team deleted: {deleted['team_name']}.")


@bot.tree.command(name='delete_tournament',description='Permanently delete a tournament and all its records after confirmation.')
async def delete_tournament(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament()
        await f.choose(f"Permanently delete {t['name']} (ID {t['tournament_id']}, {t['status']})?\n"
            'This removes all its draft data, tournament rosters, rounds, battle results, Pokemon statistics, '
            'trade history, announcement records and result audit history from the database. '
            'Its results will also disappear from career totals. Registered teams and other tournaments remain. '
            'Previously posted Discord messages remain. This cannot be undone.',[('Permanently delete',True)])
        # Coordinate with announcement delivery so its loaded queue cannot outlive deletion.
        async with bot.delivery_lock:
            deleted=store.delete_tournament(t['tournament_id'],f.guild)
        await f.say(f"Deleted {deleted['name']} and all its tournament records.")
        await recap(f,f"Tournament permanently deleted: {deleted['name']}.")


@bot.tree.command(name='create_tournament',description='Create a tournament through private setup forms.')
async def create_tournament(i:discord.Interaction,custom_board:discord.Attachment|None=None):
    async with Flow(i) as f:
        registered=store.teams(f.guild)
        if len(registered)<2:
            raise RuleError('Use /add_team to register at least two teams first.')
        name=await f.ask('Click the answer button and input the name for the tournament')
        rounds=await f.integer('Click the answer button and input how many rounds you want the regular seasons you want')
        teams=await select_teams(f,registered,
            'Click on answer and input which teams are in the tournament seperated by comma (example Team1,Team2,ect)')
        fmt=await f.choose('Select your draft format\n'
            'Point: Select pokemon on a point board and build your team\n'
            'Manual: Pick pokemon from the pokedex with no points or restrictions\n\n'
            'if you want more information cancel the tournament and use /help_draft for more info',
            [('Point draft','point'),('Manual draft','manual')])
        if fmt=='point':
            source=await f.choose('Which point board do you want to use the standard WD40 UCL Board or use your own board in a parsed txt file',
                [('WD-40 UCL board','default'),('Custom attached .txt','custom')])
            if source=='custom':
                if not custom_board or not custom_board.filename.lower().endswith('.txt') or custom_board.size>2_000_000:
                    raise RuleError('Restart /create_tournament with a .txt file in the custom_board option (max 2 MB).')
                board=parse_board((await custom_board.read()).decode('utf-8-sig'))
            else:
                board=parse_board((ROOT/'pokemon_draft_board.txt').read_text(encoding='utf-8-sig'))
            points=await f.integer('Click answer and input how many points each team is allowed for the draft',maximum=10000)
        else:
            board=parse_board((ROOT/'full pokemon draft board.txt').read_text(encoding='utf-8-sig'),manual=True)
            points=None
        minimum=await f.integer('Click answer and input the minimum amount of pokemon each team must have',maximum=30)
        maximum=await f.integer('Click answer and input the maximum amount of pokemon each team can have',minimum=minimum,maximum=30)
        order=await f.choose('How do you want to set the snake draft order\n'
            'Random: Nev will set the drafting for you complete random\n'
            'Manual: Input the draft order manually',[('Random','random'),('Manual','manual')])
        if order=='random':
            import random
            random.SystemRandom().shuffle(teams)
        else:
            while True:
                ordered=await select_teams(f,[t for t in registered if t['team_id'] in teams],'List every tournament team in draft order.')
                if set(ordered)==set(teams):
                    teams=ordered
                    break
                await f.choose('Include every tournament team exactly once.',[('Retry',True)])
        divisions=None
        manual=None
        while True:
            mode=await f.choose('How do you want format the schedule\n'
                'Random avoid Repeats: Fight someone new every round til you have fought everyone\n'
                'Random allow Repeats: Set fights for the round completely randomly\n'
                'Divisional: Create and fight in divisions to become the division champ and move in to finals\n'
                'Manual: Create your own schedule\n\n'
                'For more info on these schedules cancel the tournament and use /help_schedule',[
                ('Random avoid repeats','avoid_repeats'),('Random allow repeats','random'),('Divisional','divisional'),('Manual schedule','manual')])
            if mode!='divisional':
                break
            count=await f.choose('Number of divisions',[(str(n),n) for n in (2,4,6,8)])
            divisions={}
            valid=True
            for n in range(1,count+1):
                group=await select_teams(f,[t for t in registered if t['team_id'] in teams],f'List teams in division {n}.')
                if any(team in divisions for team in group):
                    valid=False
                    break
                divisions.update({team:n for team in group})
            sizes=[list(divisions.values()).count(n) for n in range(1,count+1)]
            if valid and set(divisions)==set(teams) and min(sizes)>0 and max(sizes)-min(sizes)<=1:
                break
            await f.choose('Invalid division formation: teams must appear once and divisions must be balanced.',[('Retry schedule',True)])
        if mode=='manual':
            manual=[]
            names={t['team_name'].casefold():t['team_id'] for t in registered if t['team_id'] in teams}
            from tournament_engine import validate_schedule
            for n in range(1,rounds+1):
                while True:
                    text=await f.ask(f'Round {n}: one matchup per line: Team A vs Team B. Byes: bye: Team C.')
                    pairs,byes=[],[]
                    try:
                        for line in text.splitlines():
                            if line.lower().startswith('bye:'):
                                byes.append(names[line[4:].strip().casefold()])
                            else:
                                a,b=line.casefold().split(' vs ')
                                pairs.append((names[a.strip()],names[b.strip()]))
                        validate_schedule(teams,[(pairs,byes)])
                    except (KeyError,ValueError):
                        await f.choose('Invalid round. Every team must appear exactly once.',[('Retry',True)])
                    else:
                        manual.append((pairs,byes))
                        break
        wildcards=0
        if mode=='divisional':
            finals='divisional'
            wildcards=await f.choose('Wildcards in addition to division winners?',[(str(n),n) for n in (0,2,4)])
            finals_size=len(set(divisions.values()))+wildcards
        else:
            finals=await f.choose('How do you want to run finals in the pokemon league\n'
                'Winners: Top teams enter a bracket and fight for first\n'
                "Redemption: The last spot in finals is held open as the players who didn't make it fight through everyone ahead of them for a spot in finals\n\n"
                '(NOTE: Divisional schedule does have unique finals with wildcard)\n\n'
                'For more info cancel the tournament and use /help_finals for more info',
                [('Winners','winners'),('Redemption','redemption')])
            sizes=(2,4,6) if finals=='winners' else (1,3,5)
            finals_size=await f.choose('Number of bracket places (redemption adds one ladder winner).',[(str(n),n) for n in sizes if n<=len(teams)-(finals=='redemption')])
        trade_limit=await ask_trade_limit(f)
        tid=await asyncio.to_thread(store.create,f.guild,i.channel_id,name=name,team_ids=teams,round_count=rounds,draft_format=fmt,
            board=board,points=points,minimum=minimum,maximum=maximum,mode=mode,divisions=divisions,manual_schedule=manual,
            finals=finals,finals_size=finals_size,wildcards=wildcards,trade_limit=trade_limit)
        await f.say(f'Tournament {name} created (ID {tid}). Use /start_draft when ready.')
        await bot.deliver()


@bot.tree.command(name='start_draft',description='Start the snake draft for a pending tournament.')
async def start_draft(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament({'pending_draft'})
        countdown=await f.choose('How long should the countdown be before the draft starts?',
            [(f"{n} minute{'s' if n!=1 else ''}",n) for n in range(1,6)]+[('No countdown time',0)])
        turn_minutes=await f.choose('How long should each draft turn last?',
            [(f"{n} minute{'s' if n!=1 else ''}",n) for n in range(1,6)])
        store.start_draft(t['tournament_id'],f.guild,countdown_minutes=countdown,turn_minutes=turn_minutes)
        await f.say(f"Draft starts in {countdown} minute{'s' if countdown!=1 else ''}." if countdown else 'Draft starts now.')
        await bot.deliver()


def board_text(rows,manual=False):
    return '\n'.join(f"{p['name']} | {p['primary_type']} / {p['secondary_type'] or '-'}"
        +(f" | cost {p['point_cost']} | Tera {p['tera_cost'] if p['tera_cost'] is not None else 'not allowed'}" if not manual else '')
        +f" | {('drafted by '+p['drafted_by']) if p['drafted_by'] else 'available'}" for p in rows) or 'No Pokemon match this lookup.'


@bot.tree.command(name='draft_pokemon',description='Privately choose and confirm your draft pick.')
async def draft_pokemon(i:discord.Interaction):
    async with Flow(i) as f:
        while True:
            t,e=store.draft_context(f.guild,f.user)
            name=await f.ask(f"Which Pokemon are you drafting for {e['team_name']}?")
            rows=store.board(t['tournament_id'],name=name)
            if not rows:
                await f.say('Pokemon not found on this board. Try again.')
                continue
            remaining=(t['points_per_team'] or 0)-sum(r['paid_cost'] for r in store.roster(e['tournament_team_id']))
            choice=await f.choose(board_text(rows,t['draft_format']=='manual')+(f'\nPoints remaining: {remaining}' if t['draft_format']=='point' else ''),[('Draft',False),('Draft with Tera',True)])
            try:
                store.draft(t['tournament_id'],f.guild,f.user,rows[0]['pokemon_id'],choice,expected_cursor=t['draft_cursor'],team_id=e['team_id'])
            except RuleError as error:
                await f.say(str(error))
                continue
            await f.say('Your pick has been saved.')
            await bot.deliver()
            break


@bot.tree.command(name='draft_done',description='Finish drafting once your minimum roster is filled.')
async def draft_done(i:discord.Interaction):
    async with Flow(i) as f:
        t,e=store.draft_context(f.guild,f.user)
        e=store.draft_done(t['tournament_id'],f.guild,f.user)
        await f.say(f"{e['team_name']} has finished drafting.")
        await bot.deliver()


@bot.tree.command(name='lookup_pokemon',description='Look up a Pokemon on your active tournament draft board.')
async def lookup_pokemon(i:discord.Interaction):
    async with Flow(i) as f:
        t,e=store.draft_context(f.guild,f.user)
        name=await f.ask('Pokemon name or dex ID')
        await f.say(board_text(store.board(t['tournament_id'],name=name),t['draft_format']=='manual'))


@bot.tree.command(name='lookup_board',description='Filter your tournament board by points, Tera cost or type.')
async def lookup_board(i:discord.Interaction):
    async with Flow(i) as f:
        t,e=store.draft_context(f.guild,f.user)
        key=await f.choose('What would you like to look up?',[('Points','points'),('Tera cost','tera'),('Type','type_name')])
        value=await f.ask('Pokemon type') if key=='type_name' else await f.integer('Point category',minimum=0,maximum=10000)
        await f.say(board_text(store.board(t['tournament_id'],**{key:value}),t['draft_format']=='manual'))


@bot.tree.command(name='start_tournament',description='Set round duration and a start date after drafting.')
async def start_tournament(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament({'ready'})
        days=await f.choose('How long are rounds?',[(f'{n} day(s)',n) for n in range(1,8)])
        raw=await f.ask('Start date (DD-MM, or DD-MM-YYYY)')
        now=datetime.now(LOCAL_ZONE)
        try:
            if len(raw.split('-'))==2:
                day,month=map(int,raw.split('-'))
                start=datetime(now.year,month,day,tzinfo=LOCAL_ZONE)
                if start.date()<now.date():
                    start=start.replace(year=now.year+1)
            else:
                start=datetime.strptime(raw,'%d-%m-%Y').replace(tzinfo=LOCAL_ZONE)
                if start.date()<now.date():
                    raise ValueError
        except ValueError:
            raise RuleError('Provide today or a future date as DD-MM or DD-MM-YYYY.') from None
        immediate=start.date()==now.date()
        if immediate:
            start=now
        store.schedule_start(t['tournament_id'],f.guild,start,days,now=now)
        await f.say('Tournament started! Round 1 is now active.' if immediate else
            'Start date saved. The scheduler will announce the tournament and rounds.')
        await bot.deliver()


def round_label(tournament,round_row):
    if round_row['phase']=='finals':
        return f"Finals {round_row['round_number']-tournament['total_rounds']}"
    return f"Round {round_row['round_number']}"


async def manual_result(f,t,correction=False):
    tid=t['tournament_id']
    if correction:
        rounds=store.query('SELECT * FROM rounds WHERE tournament_id=? ORDER BY round_number',(tid,))
        number=await f.pick('Which round?',[(round_label(t,r),r['round_number']) for r in rounds])
    else:
        eligible=store.query('''SELECT DISTINCT r.* FROM rounds r JOIN battles b USING(round_id)
            WHERE r.tournament_id=? AND r.round_number<=? AND b.status='pending'
            AND (r.round_number=? OR (?='active' AND r.phase='regular')) ORDER BY round_number''',
            (tid,t['current_round'],t['current_round'],t['status']))
        number=await f.pick('Which round? Overdue regular-season rounds are included.',[(round_label(t,r),r['round_number']) for r in eligible])
    matches=[b for b in store.battles(tid,number) if b['status']==('complete' if correction else 'pending')]
    b=await f.pick('Which match?',[(f"{b['team_a']} vs {b['team_b']}",b) for b in matches])
    winner=await f.choose('Which team won?',[(b['team_a'],b['team_a_entry_id']),(b['team_b'],b['team_b_entry_id'])])
    stats=[]
    for label,entry in ((b['team_a'],b['team_a_entry_id']),(b['team_b'],b['team_b_entry_id'])):
        default=store.score_text(b['battle_id'],entry) if correction else ''
        while True:
            raw=await f.ask(f'{label}: enter all 1–6 Pokemon brought, including unused Pokemon, as Name(kills/faints).\nRoster: '+', '.join(r['name'] for r in store.roster(entry)),default)
            try:
                stats.append(store.parse_scores(entry,raw,battle_id=b['battle_id'] if correction else None))
                break
            except RuleError as error:
                await f.say(str(error))
    await f.choose('Save this result and update tournament statistics?', [('Save',True)])
    store.record(tid,f.guild,b['battle_id'],winner,*stats,f.user,correction=correction)
    await f.say('Battle result saved. Standings and Pokemon totals are updated.')
    await bot.deliver()


@bot.tree.command(name='record_battle',description='Save a scheduled battle from a replay link or manual scores.')
async def record_battle(i:discord.Interaction):
    async with Flow(i) as f:
        mode=await f.choose('How will you record this battle?',[('Manual input','manual'),('Replay link','link')])
        t=await f.tournament({'active','finals'})
        if mode=='manual':
            await manual_result(f,t)
        else:
            number=await f.pick('Which round does the replay belong to?',[(round_label(t,r),r['round_number']) for r in
                store.query('SELECT * FROM rounds WHERE tournament_id=? AND round_number<=? ORDER BY round_number',(t['tournament_id'],t['current_round']))])
            url=await f.ask('Showdown replay URL')
            content=await fetch_replay(url)
            result=parse_replay(content,replay_url=url,registered_teams=store.registered_rosters(t['tournament_id'],f.guild))
            await f.say(json.dumps(result.as_dict(),indent=2,ensure_ascii=False))
            await f.choose('Record this replay in the database?', [('Record',True)])
            store.record_replay(t['tournament_id'],f.guild,result,f.user,number)
            await f.say('Replay recorded. Standings and Pokemon totals are updated.')
            await bot.deliver()


@bot.tree.command(name='change_battle',description='Correct a recorded result and recalculate its statistics.')
async def change_battle(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament()
        await manual_result(f,t,True)


@bot.tree.command(name='show_schedule',description='View the full schedule for an upcoming or ongoing tournament.')
async def show_schedule(i:discord.Interaction):
    async with Flow(i) as f:
        tournaments=store.tournaments_with_schedules(f.guild)
        if not tournaments:
            raise RuleError('There are no active tournaments with a schedule in this server.')
        t=await f.pick('Which tournament would you like to see the schedule for?',[
            (f"{t['name']} ({t['status']})",t) for t in tournaments])
        await f.say(store.full_schedule(t['tournament_id'],f.guild))
        await recap(f,f"{i.user.display_name} viewed the full schedule for {t['name']}.")


@bot.tree.command(name='find_battle',description='Find a battle recording by tournament, round and matchup.')
async def find_battle(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament()
        tid=t['tournament_id']
        rounds=store.query('SELECT * FROM rounds WHERE tournament_id=? ORDER BY round_number',(tid,))
        if not rounds:
            raise RuleError('This tournament has no rounds yet.')
        selected=await f.pick('Which round is the battle in?',[
            (round_label(t,r),r) for r in rounds])
        battles=store.battles(tid,selected['round_number'])
        if not battles:
            raise RuleError('There are no battles in this round. Teams with byes have no battle recording.')
        battle=await f.pick('Which battle are you looking for?',[
            (f"{b['team_a']} vs {b['team_b']}",b) for b in battles])
        context=f"{t['name']} — {round_label(t,selected)}\n{battle['team_a']} vs {battle['team_b']}"
        if battle['battle_url']:
            await f.say(context,embed=discord.Embed(title='Watch battle recording',url=battle['battle_url']))
        else:
            await f.say(context+'\nNo battle recording link is available for this matchup.')
        await recap(f,f"{i.user.display_name} looked up a battle in {t['name']}, {round_label(t,selected)}.")


@bot.tree.command(name='analyze_replay',description='Privately inspect a replay without recording it.')
async def analyze_replay(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament()
        url=await f.ask('Showdown replay URL')
        result=parse_replay(await fetch_replay(url),replay_url=url,registered_teams=store.registered_rosters(t['tournament_id'],f.guild))
        await f.say(json.dumps(result.as_dict(),indent=2,ensure_ascii=False))


@bot.tree.command(name='standing',description='View standings for a current or past tournament.')
async def standing(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament()
        rows=store.standings(t['tournament_id'],f.guild)
        await f.say(t['name']+'\n'+'\n'.join(f"{n}. {r['team_name']}: {r['wins']}W {r['losses']}L {r['differential']:+}" for n,r in enumerate(rows,1)))
        await recap(f,f"{i.user.display_name} viewed standings for {t['name']}.")


@bot.tree.command(name='pokemon_leaderboard',description='View tournament Pokemon kills and faints.')
async def pokemon_leaderboard(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament()
        rows=store.leaderboard(t['tournament_id'])
        await f.say('\n'.join(f"{r['name']} ({r['team_name']}): {r['kills']} kills / {r['faints']} faints" for r in rows) or 'No battles recorded yet.')
        await recap(f,f"{i.user.display_name} viewed the Pokemon leaderboard for {t['name']}.")


@bot.tree.command(name='skip_round',description='Advance the regular season immediately.')
async def skip_round(i:discord.Interaction):
    async with Flow(i) as f:
        t=await f.tournament({'active'})
        store.skip_round(t['tournament_id'],f.guild)
        await f.say(f"Skipped round {t['current_round']} of {t['name']}. Pending results can still be recorded.")
        await bot.deliver()


@bot.tree.command(name='team_stats',description='View team logo, current rosters and career statistics.')
async def team_stats(i:discord.Interaction):
    async with Flow(i) as f:
        team=await f.pick('Which team?',[(t['team_name'],t) for t in store.teams(f.guild)])
        data=store.team_stats(f.guild,team['team_id'])
        lines=[team['team_name'],f"Showdown: {', '.join(team_usernames(team))}"]
        for season in data['tournaments']:
            lines.append(f"{season['tournament']} ({season['status']}): {season['wins']}W {season['losses']}L {season['differential']:+}\nRoster: "+', '.join(season['roster']))
            limit='unlimited' if season['trade_limit'] is None else season['trade_limit']
            lines.append(f"Trade points: {season['trade_points_used']} used / {limit}.")
        c=data['career']
        lines.append(f"Career: {c['wins']}W {c['losses']}L {c['differential']:+}")
        await f.say('\n'.join(lines))
        if team['logo_file_key'] and Path(team['logo_file_key']).is_file():
            await f.say(team['team_name'],file=discord.File(team['logo_file_key'],filename='team-logo.png'))
        await recap(f,f"{i.user.display_name} viewed statistics for {team['team_name']}.")


@bot.tree.command(name='pokemon_stats',description='View current and career battle statistics for a Pokemon.')
async def pokemon_stats(i:discord.Interaction):
    async with Flow(i) as f:
        name=await f.ask('Which Pokemon? Use its drafted form name.')
        data=store.pokemon_stats(f.guild,name)
        active=[t for t in data['tournaments'] if t['status']!='complete' and t['on_roster']]
        title=safe(data['name'])[:240]
        embed=discord.Embed(title=title,color=discord.Color.blue())
        if not active:
            embed.description='Not currently active in a tournament.'
        for tournament in active:
            if len(embed.fields)==24:
                await f.say('',embed=embed)
                embed=discord.Embed(title=title+' (continued)',color=discord.Color.blue())
            embed.add_field(name=safe(tournament['tournament']),value=
                f"Kills: {tournament['kills']}\nFaints: {tournament['faints']}\n"
                f"Wins: {tournament['wins']}\nLosses: {tournament['losses']}",inline=False)
        career=data['career']
        embed.add_field(name='Career stats',value=
            f"Kills: {career['kills']}\nFaints: {career['faints']}\nWins: {career['wins']}",inline=False)
        await f.say('',embed=embed)
        await recap(f,f'{i.user.display_name} viewed Pokemon statistics for {name}.')


@bot.tree.command(name='configure_channel',description='Set the command channel and public announcement channel.')
async def configure_channel(i:discord.Interaction,commands_channel:discord.TextChannel,announcements_channel:discord.TextChannel):
    async with Flow(i) as f:
        for channel in (commands_channel,announcements_channel):
            perms=channel.permissions_for(i.guild.me)
            if not perms.view_channel or not perms.send_messages or not perms.attach_files:
                raise RuleError('The bot needs View Channel, Send Messages and Attach Files in both channels.')
        store.configure(f.guild,commands_channel.id,announcements_channel.id)
        await f.say('Channels configured.')
        await recap(f,'Tournament command and announcement channels updated.')


@bot.tree.command(name='tournament_role',description='Choose the announcement role for an active tournament.')
async def tournament_role(i:discord.Interaction,role:discord.Role):
    async with Flow(i) as f:
        if role.is_default():
            raise RuleError('Choose a tournament role rather than @everyone.')
        t=await f.tournament({'pending_draft','drafting','ready','scheduled','active','finals'})
        store.set_role(t['tournament_id'],f.guild,role.id)
        await f.say('Tournament role saved.')
        await bot.deliver()


async def ask_trade_limit(f):
    while True:
        raw=await f.ask('Trade-point limit per team for this tournament? Enter a whole number (0 disables trades). Any other text means unlimited.',text_cancel=False)
        try:
            return parse_trade_limit(raw)
        except RuleError as error:
            await f.say(str(error))


async def choose_trade_tournament(f):
    rows=store.trade_tournaments(f.guild,f.user)
    if not rows:
        raise RuleError('You do not have a team eligible to trade. Trades open after drafting and close when the tournament ends.')
    t=await f.pick('Which team and tournament would you like to trade in?',[(f"{t['name']} — {t['team_name']}",t) for t in rows])
    balance=store.trade_balance(t['tournament_id'],f.guild,f.user,team_id=t['team_id'])
    limit='unlimited' if balance['trade_limit'] is None else str(balance['trade_limit'])
    await f.say(f"{balance['team_name']}: {balance['trade_points_used']} trade points used / {limit}.\n"
        +(f"Roster points remaining: {balance['points_remaining']}." if balance['points_remaining'] is not None else 'Roster points are disabled for this manual draft.'))
    return t


def trade_summary(plan):
    names=lambda rows:', '.join(f"{r['name']}"+(' [Tera]' if r['with_tera'] else '') for r in rows) or 'none'
    partner=plan['participants'][1]['team_name'] if plan['target'] is not None else 'Bank'
    lines=[f"{plan['tournament_name']}: {plan['participants'][0]['team_name']} ↔ {partner}",
        'Sending: '+names(plan['give']),'Receiving: '+names(plan['want'])]
    for p in plan['participants']:
        cap='unlimited' if plan['trade_limit'] is None else str(plan['trade_limit'])
        lines.append(f"{p['team_name']}: {p['count_after']} Pokemon after trade; costs {p['trade_points']} trade points ({p['used_after']} used / {cap}).")
        if plan['points_per_team'] is not None:
            lines.append(f"Roster points: {p['points_after']} / {plan['points_per_team']}; {plan['points_per_team']-p['points_after']} remaining.")
    return '\n'.join(lines)


async def trade_names(f,entry,question):
    await f.say('Current roster:\n'+'\n'.join(f"{r['name']} — {r['paid_cost']} roster points"+(' [Tera]' if r['with_tera'] else '') for r in store.roster(entry)))
    while True:
        raw=await f.ask(question+'\nUse Pokemon 1, Pokemon 2, etc., or NONE for no Pokemon.')
        try:
            names=pokemon_names(raw)
            roster={r['name'].casefold() for r in store.roster(entry)}
            if any(n.casefold() not in roster for n in names):
                raise RuleError('Select Pokemon from this team\'s current roster.')
            return names
        except RuleError as error:
            await f.say(str(error))


class TradeApprovalView(discord.ui.View):
    """Owner-only approval with persistent IDs; pending offers survive restarts."""
    def __init__(self,trade_id):
        super().__init__(timeout=None)
        self.trade_id=trade_id
        for label,accept,style in [('Accept trade',True,discord.ButtonStyle.success),('Decline trade',False,discord.ButtonStyle.danger)]:
            button=discord.ui.Button(label=label,style=style,custom_id=f'tournament_trade:{trade_id}:{"accept" if accept else "decline"}')
            async def respond(i,choice=accept):
                await self.respond(i,choice)
            button.callback=respond
            self.add_item(button)

    async def respond(self,i,accept):
        await i.response.defer(ephemeral=True,thinking=True)
        try:
            result=await asyncio.to_thread(store.respond_trade,self.trade_id,i.guild_id,i.user.id,accept)
        except RuleError as error:
            await i.followup.send(safe(str(error)),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
            return
        await i.followup.send(safe(result['message']),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
        self.stop()
        try:
            await i.message.edit(content=f"Trade #{self.trade_id}: {result['status']}.",view=None,attachments=[],allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception('Could not update resolved trade message %s',self.trade_id)
        await bot.deliver()

    async def on_error(self,i,error,item):
        log.error('Trade approval failed',exc_info=(type(error),error,error.__traceback__))
        if i.response.is_done():
            await i.followup.send('Could not finish the trade action. Check the bot log and the current offer status.',ephemeral=True)
        else:
            await i.response.send_message('Could not finish the trade action. Please try again.',ephemeral=True)


@bot.tree.command(name='trade_bank',description='Trade your tournament Pokemon with the available bank.')
async def trade_bank(i:discord.Interaction):
    async with Flow(i) as f:
        t=await choose_trade_tournament(f)
        tid=t['tournament_id']
        give=await trade_names(f,t['tournament_team_id'],'Which Pokemon would you like to drop into the bank?')
        refund=store.bank_drop_preview(tid,f.guild,f.user,give,team_id=t['team_id'])
        await f.say(f"Dropping these Pokemon returns {refund['refund']} roster points. "
            +(f"You would have {refund['available_points']} points available to spend." if refund['available_points'] is not None else 'Roster points are disabled.')
            +' Nothing has changed yet.')
        available=[p for p in store.board(tid) if not p['drafted_by']]
        await f.say('Available bank Pokemon:\n'+board_text(available,t['draft_format']=='manual'))
        while True:
            raw=await f.ask('Which bank Pokemon would you like to add? Use Pokemon 1, Pokemon 2, etc., or NONE.')
            try:
                want=pokemon_names(raw)
                plan=store.preview_trade(tid,f.guild,f.user,give,want,team_id=t['team_id'])
                break
            except RuleError as error:
                await f.say(str(error))
        await f.choose(trade_summary(plan)+'\nConfirm this bank trade?', [('Confirm trade',True)])
        trade_id=store.trade_bank(tid,f.guild,f.user,give,want,expected=plan,team_id=t['team_id'])
        await f.say(f'Trade #{trade_id} completed. Your roster and trade-point balance have been saved.')
        await bot.deliver()


@bot.tree.command(name='trade_player',description='Offer a Pokemon trade to another team in your tournament.')
async def trade_player(i:discord.Interaction):
    async with Flow(i) as f:
        t=await choose_trade_tournament(f)
        tid=t['tournament_id']
        give=await trade_names(f,t['tournament_team_id'],'Which of your Pokemon would you like to offer?')
        entries=[e for e in store.entries(tid,f.guild) if e['tournament_team_id']!=t['tournament_team_id']]
        other=await f.pick('Which team would you like to trade with?',[(e['team_name'],e) for e in entries])
        want=await trade_names(f,other['tournament_team_id'],'Which Pokemon would you like from the other team?')
        plan=store.preview_trade(tid,f.guild,f.user,give,want,target=other['tournament_team_id'],team_id=t['team_id'])
        await f.choose(trade_summary(plan)+'\nSend this offer to the other owner? It expires in 24 hours.',[('Send offer',True)])
        settings=store.query('SELECT announcement_channel_id FROM guild_settings WHERE guild_id=?',(str(f.guild),))
        channel_id=(settings[0]['announcement_channel_id'] if settings else None) or t['announcement_channel_id']
        trade_id=store.propose_trade(tid,f.guild,f.user,give,want,other['tournament_team_id'],expected=plan,channel=channel_id,team_id=t['team_id'])
        view=TradeApprovalView(trade_id)
        try:
            channel=bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
            summary=trade_summary(plan)
            owner_id=int(other['discord_user_id'])
            prefix=f'<@{owner_id}> Trade offer #{trade_id}. Only you can accept or decline. Expires in 24 hours.\n'
            kwargs={'view':view,'allowed_mentions':discord.AllowedMentions(users=[discord.Object(id=owner_id)],roles=False,everyone=False)}
            if len(summary)>1500:
                kwargs['file']=discord.File(io.BytesIO(summary.encode('utf-8')),filename=f'trade-{trade_id}.txt')
                content=prefix+'Review the attached trade terms before choosing.'
            else:
                content=prefix+safe(summary)
            message=await channel.send(content,**kwargs)
        except discord.HTTPException as error:
            view.stop()
            store.cancel_trade_delivery(trade_id,f.user)
            raise RuleError('The trade offer could not be posted. No Pokemon or trade points changed. Check announcement-channel permissions.') from error
        # The custom IDs can be restored even if saving the message ID fails.
        store.save_trade_message(trade_id,channel.id,message.id)
        await f.say(f'Trade offer #{trade_id} sent to {other["team_name"]}. Pokemon and trade points change only if its owner accepts and the trade is still valid.')


HELP={
    'help_tournament':'Use /add_team, then /create_tournament. Have your teams, board, roster limits, draft order, schedule and finals plan ready. After creation use /start_draft and /start_tournament. All setup forms are private; saved actions have public recaps.',
    'help_draft':'Point drafts use a tournament-specific board and budget; Manual drafts use the full board with points disabled. Both use snake order, unique Pokemon picks and minimum/maximum rosters. Tera cost is the total price of the Tera-enabled pick, not an extra charge. Choose 1–5 minutes per turn during /start_draft. Each turn mentions the owner and shows their budget, roster and roster limits. Timeouts skip a turn. Use /draft_done after reaching the minimum; it identifies your team automatically. If you own multiple unfinished teams, use it on that team’s turn.',
    'help_point_board':'UTF-8 .txt format, one row per Pokemon: ((479.0),(Rotom),(Electric),(Ghost),(10),(12)). Forms use decimal dex IDs. Use (None) for no secondary type and (-) for unavailable Tera. Tera price is the total draft cost. Attach your custom file using /create_tournament custom_board. The WD-40 template is attached.',
    'help_schedule':'Avoid repeats uses complete round-robin cycles, balancing byes. Random allows repeated opponents and byes. Divisional requires 2, 4, 6 or 8 balanced divisions; odd rounds play within divisions and even rounds outside them. Unavoidable unmatched teams get byes. Manual entry uses one Team A vs Team B per line, or bye: Team C. Every team must appear once each round.',
    'help_finals':'Winners: 2, 4 or 6 teams. Four seeds play 1 vs 4 and 2 vs 3. Six gives seeds 1 and 2 byes; 3 vs 6 feeds 1 and 4 vs 5 feeds 2. Redemption reserves 1, 3 or 5 places; everyone else climbs from the bottom, and the ladder winner joins the bracket. Divisional uses each division winner and 0, 2 or 4 wildcards. Regular ties use record, differential, head-to-head, then a saved random lottery. Finals advance after results, without timers.',
}


def register_help(name,text):
    async def help_command(i:discord.Interaction):
        async with Flow(i) as f:
            if name=='help_point_board':
                await f.say(text,file=discord.File(ROOT/'pokemon_draft_board.txt'))
            else:
                await f.say(text)
    bot.tree.add_command(app_commands.Command(name=name,description=text[:95],callback=help_command))


for name,text in HELP.items():
    register_help(name,text)


LOCAL_SETTINGS = ROOT / '.env'


def read_local_settings():
    try:
        lines=LOCAL_SETTINGS.read_text(encoding='utf-8-sig').splitlines()
    except FileNotFoundError:
        return {}
    except OSError:
        raise SystemExit('Could not read the local .env file. Check its file permissions.') from None
    settings={}
    for line in lines:
        key,separator,value=line.strip().partition('=')
        if separator and key.strip() in ('DISCORD_TOKEN','DISCORD_TEST_GUILD_ID'):
            value=value.strip()
            if len(value)>=2 and value[0]==value[-1] and value[0] in "\"'":
                value=value[1:-1]
            settings[key.strip()]=value
    return settings


def save_local_settings(token,guild):
    # Preserve unrelated settings; never include credential values in diagnostics.
    try:
        lines=LOCAL_SETTINGS.read_text(encoding='utf-8-sig').splitlines()
    except FileNotFoundError:
        lines=[]
    lines=[line for line in lines if line.strip().partition('=')[0].strip()
        not in ('DISCORD_TOKEN','DISCORD_TEST_GUILD_ID')]
    lines.extend([f'DISCORD_TOKEN={token}',f'DISCORD_TEST_GUILD_ID={guild}'])
    temporary=LOCAL_SETTINGS.with_name(f'.env.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text('\n'.join(lines)+'\n',encoding='utf-8')
        temporary.replace(LOCAL_SETTINGS)
    finally:
        temporary.unlink(missing_ok=True)


def validate_bot_token(token):
    # Windows console password input can receive Ctrl+V as a literal control
    # character. Reject malformed input locally, without logging any of it.
    if not token.isascii() or any(ord(c)<33 or ord(c)==127 or c in "\"'" for c in token):
        raise ValueError('The token contains spaces, quotes, or hidden characters. Copy only the bot token. '
            'On Windows, try right-clicking to paste instead of Ctrl+V, then press Enter.')


def main():
    settings=read_local_settings()
    token=os.getenv('DISCORD_TOKEN','').strip() or settings.get('DISCORD_TOKEN','').strip()
    if 'DISCORD_TEST_GUILD_ID' not in os.environ and settings.get('DISCORD_TEST_GUILD_ID'):
        os.environ['DISCORD_TEST_GUILD_ID']=settings['DISCORD_TEST_GUILD_ID']
    if token:
        try:
            validate_bot_token(token)
        except ValueError as error:
            if not sys.stdin.isatty():
                raise SystemExit(str(error)) from None
            print(str(error))
            token=''
    if not token:
        if not sys.stdin.isatty():
            raise SystemExit('DISCORD_TOKEN is missing. Run this script in a PowerShell or Command Prompt window to enter and save it privately, or set DISCORD_TOKEN in .env or the launch environment.')
        try:
            print('Your token and server ID will be saved locally in .env for future starts.')
            while True:
                token=getpass.getpass('Paste your Discord bot token (hidden; on Windows, right-click to paste), then press Enter: ').strip()
                if not token:
                    raise SystemExit('No token entered. Run the bot again and paste the token at the prompt.')
                try:
                    validate_bot_token(token)
                    break
                except ValueError as error:
                    print(str(error))
            if not os.getenv('DISCORD_TEST_GUILD_ID','').strip():
                while True:
                    guild=input('Discord server ID (Enter to register commands globally): ').strip()
                    if not guild:
                        os.environ.pop('DISCORD_TEST_GUILD_ID',None)
                        break
                    if guild.isascii() and guild.isdigit() and 0<int(guild)<2**64:
                        os.environ['DISCORD_TEST_GUILD_ID']=guild
                        break
                    print('Enter the numeric server ID, not its name or an invite link.')
            try:
                save_local_settings(token,os.getenv('DISCORD_TEST_GUILD_ID','').strip())
            except OSError:
                print('Could not save .env. The bot can run now, but you will need to enter the token again next time.')
            else:
                print('Saved startup credentials locally. Future starts will use .env automatically.')
        except (EOFError,KeyboardInterrupt):
            raise SystemExit('Startup canceled. Run the bot again in an interactive terminal.') from None
    logging.basicConfig(level=logging.INFO)
    bot.run(token)


if __name__=='__main__':
    main()
