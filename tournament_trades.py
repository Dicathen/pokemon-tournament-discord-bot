"""Atomic roster trades and per-team trade-point accounting.

Roster rows never change owner. Departures deactivate memberships; arrivals create
or reactivate memberships for the receiving team, preserving battle-stat foreign keys.
"""
import json
from datetime import datetime, timedelta, timezone

from roster import species_family
from tournament_errors import RuleError

TRADE_STATUSES={'ready','scheduled','active','finals'}


def now_utc():
    return datetime.now(timezone.utc)


def pokemon_names(text):
    if text.strip().casefold() in ('none','-'):
        return []
    names=[n.strip() for n in text.split(',')]
    if not names or any(not n for n in names) or len(names)>30:
        raise RuleError('List Pokemon separated by commas, or NONE for no Pokemon on this side.')
    if len({n.casefold() for n in names})!=len(names):
        raise RuleError('List each Pokemon only once.')
    return names


def parse_trade_limit(text):
    try:
        value=int(text.strip())
    except ValueError:
        return None
    if value<0:
        raise RuleError('Trade limits cannot be negative. Use 0 to disable trades or text for unlimited.')
    return value


class TradeStoreMixin:
    @staticmethod
    def validate_trade_limit(limit):
        if limit is not None and (type(limit) is not int or limit<0):
            raise RuleError('Trade limit must be a nonnegative integer, or unlimited.')

    def trade_tournaments(self,guild,user):
        return self.query('''SELECT t.*,e.tournament_team_id,e.team_id,team.team_name FROM tournaments t
            JOIN tournament_teams e USING(tournament_id) JOIN teams team USING(team_id)
            WHERE t.guild_id=? AND team.discord_user_id=? AND team.deleted_at IS NULL AND t.status IN ('ready','scheduled','active','finals')
            ORDER BY t.tournament_id DESC''',(str(guild),str(user)))

    def _trade_roster(self,db,entry):
        return [dict(r) for r in db.execute('''SELECT r.*,p.name FROM tournament_roster r
            JOIN pokemon p USING(pokemon_id) WHERE tournament_team_id=? AND is_active=1 ORDER BY roster_id''',(entry,))]

    def _trade_usage(self,db,entry):
        return db.execute('''SELECT COALESCE(SUM(p.trade_points),0) FROM trade_participants p
            JOIN trades t USING(trade_id) WHERE p.tournament_team_id=? AND t.status='completed' ''',(entry,)).fetchone()[0]

    def _trade_member(self,db,t,user,team_id=None):
        if t['status'] not in TRADE_STATUSES:
            raise RuleError('Trades are available after the draft ends and before the tournament is complete.')
        entries=db.execute('''SELECT e.*,team.team_name,team.discord_user_id FROM tournament_teams e
            JOIN teams team USING(team_id) WHERE e.tournament_id=? AND team.discord_user_id=?
            AND team.deleted_at IS NULL AND (? IS NULL OR e.team_id=?)''',
            (t['tournament_id'],str(user),team_id,team_id)).fetchall()
        if not entries:
            raise RuleError('You do not own a team in this tournament.')
        if len(entries)>1:
            raise RuleError('Choose which of your teams is trading.')
        return dict(entries[0])

    def trade_balance(self,tid,guild,user,*,team_id=None):
        with self.db() as db:
            t=self.tournament(db,tid,guild)
            e=self._trade_member(db,t,user,team_id)
            spent=sum(r['paid_cost'] for r in self._trade_roster(db,e['tournament_team_id']))
            used=self._trade_usage(db,e['tournament_team_id'])
            return {'entry_id':e['tournament_team_id'],'team_name':e['team_name'],'roster_points':spent,
                'points_remaining':t['points_per_team']-spent if t['draft_format']=='point' else None,
                'trade_points_used':used,'trade_limit':t['trade_limit'],
                'trade_points_remaining':None if t['trade_limit'] is None else t['trade_limit']-used}

    def set_trade_limit(self,tid,guild,limit):
        self.validate_trade_limit(limit)
        with self.db(True) as db:
            t=self.tournament(db,tid,guild)
            if t['status']=='complete':
                raise RuleError('A completed tournament cannot change its trade limit.')
            if limit is not None:
                for e in self._entries(db,tid):
                    if self._trade_usage(db,e['tournament_team_id'])>limit:
                        raise RuleError('The new limit cannot be below a team\'s already-used trade points.')
            db.execute('UPDATE tournaments SET trade_limit=? WHERE tournament_id=?',(limit,tid))
            self._announce(db,tid,f"Trade-point limit for each team in {t['name']}: {limit if limit is not None else 'unlimited'}.")

    def _selected_pokemon(self,roster,names):
        if isinstance(names,str):
            names=pokemon_names(names)
        if len(names)>30 or len({n.casefold() for n in names})!=len(names):
            raise RuleError('List each Pokemon only once (up to 30).')
        by_name={r['name'].casefold():r for r in roster}
        if any(n.casefold() not in by_name for n in names):
            raise RuleError('One or more selected Pokemon are not on the selected team\'s current roster.')
        return [by_name[n.casefold()] for n in names]

    def bank_drop_preview(self,tid,guild,user,drop,*,team_id=None):
        with self.db() as db:
            t=self.tournament(db,tid,guild)
            e=self._trade_member(db,t,user,team_id)
            roster=self._trade_roster(db,e['tournament_team_id'])
            selected=self._selected_pokemon(roster,drop)
            spent=sum(r['paid_cost'] for r in roster)
            refund=sum(r['paid_cost'] for r in selected)
            return {'dropped':[r['name'] for r in selected],'refund':refund,
                'available_points':t['points_per_team']-spent+refund if t['draft_format']=='point' else None}

    def _trade_plan(self,db,t,user,give,want,target=None,team_id=None):
        a=self._trade_member(db,t,user,team_id)
        a_id=a['tournament_team_id']
        ar=self._trade_roster(db,a_id)
        outgoing=self._selected_pokemon(ar,give)
        b=None
        br=[]
        if target is not None:
            b=next((dict(e) for e in self._entries(db,t['tournament_id']) if e['tournament_team_id']==target),None)
            if not b or target==a_id:
                raise RuleError('Choose a different team in this tournament.')
            br=self._trade_roster(db,target)
            incoming=self._selected_pokemon(br,want)
        else:
            if isinstance(want,str):
                want=pokemon_names(want)
            board=[dict(r) for r in db.execute('''SELECT p.*,c.point_cost AS paid_cost,0 AS with_tera
                FROM tournament_pokemon_costs c JOIN pokemon p USING(pokemon_id)
                WHERE c.tournament_id=? AND NOT EXISTS (SELECT 1 FROM tournament_roster r
                JOIN tournament_teams e USING(tournament_team_id) WHERE e.tournament_id=c.tournament_id
                AND r.pokemon_id=c.pokemon_id AND r.is_active=1)''',(t['tournament_id'],))]
            incoming=self._selected_pokemon(board,want)
            if t['draft_format']=='manual':
                incoming=[dict(r,paid_cost=0) for r in incoming]
        if not outgoing and not incoming:
            raise RuleError('A trade must send or receive at least one Pokemon.')
        if {r['pokemon_id'] for r in outgoing}&{r['pokemon_id'] for r in incoming}:
            raise RuleError('A Pokemon cannot be on both sides of the same trade.')
        charge=max(len(outgoing),len(incoming))
        participants=[]
        for e,current,sent,received in [(a,ar,outgoing,incoming)]+([(b,br,incoming,outgoing)] if b else []):
            sent_ids={r['pokemon_id'] for r in sent}
            final=[r for r in current if r['pokemon_id'] not in sent_ids]+received
            if not t['min_roster']<=len(final)<=t['max_roster']:
                raise RuleError(f"{e['team_name']} would have {len(final)} Pokemon; allowed: {t['min_roster']}–{t['max_roster']}.")
            if len({species_family(r['name']) for r in final})!=len(final):
                raise RuleError(f"{e['team_name']} would have duplicate forms of the same species.")
            before=sum(r['paid_cost'] for r in current)
            after=sum(r['paid_cost'] for r in final)
            if t['draft_format']=='point' and after>t['points_per_team']:
                raise RuleError(f"{e['team_name']} would spend {after} roster points, above its {t['points_per_team']}-point budget.")
            used=self._trade_usage(db,e['tournament_team_id'])
            if t['trade_limit'] is not None and used+charge>t['trade_limit']:
                raise RuleError(f"{e['team_name']} needs {charge} trade points but has only {t['trade_limit']-used} remaining.")
            participants.append({'entry_id':e['tournament_team_id'],'team_name':e['team_name'],
                'owner_id':e['discord_user_id'],'revision':e['roster_revision'],
                'sent':len(sent),'received':len(received),'trade_points':charge,'used_before':used,
                'used_after':used+charge,'points_before':before,'points_after':after,'count_after':len(final),
                'snapshot':[(r['roster_id'],r['pokemon_id'],r['paid_cost'],r['with_tera']) for r in current]})
        return {'tournament_id':t['tournament_id'],'tournament_name':t['name'],
            'give':[dict(r) for r in outgoing],'want':[dict(r) for r in incoming],
            'participants':participants,'target':target,'trade_limit':t['trade_limit'],
            'points_per_team':t['points_per_team'] if t['draft_format']=='point' else None}

    def preview_trade(self,tid,guild,user,give,want,target=None,*,team_id=None):
        with self.db() as db:
            return self._trade_plan(db,self.tournament(db,tid,guild),user,give,want,target,team_id)

    def _same_trade(self,old,new):
        # JSON round-trip normalizes tuple/list representation after persistence.
        def fingerprint(plan):
            return json.dumps({k:plan[k] for k in ('give','want','participants','target','trade_limit','points_per_team')},sort_keys=True)
        if fingerprint(old)!=fingerprint(new):
            raise RuleError('The rosters, budgets or trade limits changed. Start a new trade so both owners can review the current terms.')

    def _save_trade(self,db,plan,user,kind,now,channel=None):
        participants=plan['participants']
        trade_id=self._next_id(db,'trades')
        return db.execute('''INSERT INTO trades(trade_id,tournament_id,kind,proposer_entry_id,recipient_entry_id,
            proposed_by,recipient_user_id,status,created_at,expires_at,proposal_json,channel_id)
            VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?)''',
            (trade_id,plan['tournament_id'],kind,participants[0]['entry_id'],plan['target'],str(user),
             participants[1]['owner_id'] if len(participants)>1 else None,now.isoformat(),
             (now+timedelta(hours=24)).isoformat() if kind=='player' else None,json.dumps(plan),
             str(channel) if channel else None)).lastrowid

    def _apply_trade(self,db,trade_id,plan,actor,now):
        a=plan['participants'][0]['entry_id']
        b=plan['target']
        transfers=[(r,a,b) for r in plan['give']]+[(r,b,a) for r in plan['want']]
        # Deactivate both sides first so exchanges and later reacquisitions work.
        for r,source,target in transfers:
            if source is not None:
                db.execute('UPDATE tournament_roster SET is_active=0 WHERE roster_id=?',(r['roster_id'],))
        for r,source,target in transfers:
            received_id=None
            if target is not None:
                previous=db.execute('SELECT roster_id FROM tournament_roster WHERE tournament_team_id=? AND pokemon_id=?',(target,r['pokemon_id'])).fetchone()
                if previous:
                    received_id=previous[0]
                    db.execute('UPDATE tournament_roster SET is_active=1,with_tera=?,paid_cost=? WHERE roster_id=?',(r['with_tera'],r['paid_cost'],received_id))
                else:
                    received_id=db.execute('INSERT INTO tournament_roster(tournament_team_id,pokemon_id,with_tera,paid_cost) VALUES(?,?,?,?)',
                        (target,r['pokemon_id'],r['with_tera'],r['paid_cost'])).lastrowid
            db.execute('INSERT INTO trade_items VALUES(?,?,?,?,?,?,?,?)',
                (trade_id,r['pokemon_id'],source,target,r.get('roster_id') if source is not None else None,received_id,r['paid_cost'],r['with_tera']))
        for p in plan['participants']:
            db.execute('INSERT INTO trade_participants VALUES(?,?,?,?,?,?,?)',
                (trade_id,p['entry_id'],p['sent'],p['received'],p['trade_points'],p['points_before'],p['points_after']))
            db.execute('UPDATE tournament_teams SET roster_revision=roster_revision+1 WHERE tournament_team_id=?',(p['entry_id'],))
        db.execute("UPDATE trades SET status='completed',resolved_at=?,resolved_by=? WHERE trade_id=?",(now.isoformat(),str(actor),trade_id))
        names=lambda rows:', '.join(r['name'] for r in rows) or 'none'
        partner=plan['participants'][1]['team_name'] if b else 'the bank'
        self._announce(db,plan['tournament_id'],f"Trade #{trade_id}: {plan['participants'][0]['team_name']} sent {names(plan['give'])} to {partner} and received {names(plan['want'])}. "
            +f"Cost: {plan['participants'][0]['trade_points']} trade points per participating team.")

    def trade_bank(self,tid,guild,user,give,want,expected,*,team_id=None):
        with self.db(True) as db:
            plan=self._trade_plan(db,self.tournament(db,tid,guild),user,give,want,team_id=team_id)
            self._same_trade(expected,plan)
            now=now_utc()
            trade_id=self._save_trade(db,plan,user,'bank',now)
            self._apply_trade(db,trade_id,plan,user,now)
            return trade_id

    def propose_trade(self,tid,guild,user,give,want,target,expected,channel=None,*,team_id=None):
        with self.db(True) as db:
            plan=self._trade_plan(db,self.tournament(db,tid,guild),user,give,want,target,team_id)
            self._same_trade(expected,plan)
            return self._save_trade(db,plan,user,'player',now_utc(),channel)

    def respond_trade(self,trade_id,guild,user,accept,now=None):
        now=now or now_utc()
        with self.db(True) as db:
            trade=db.execute('''SELECT tr.* FROM trades tr JOIN tournaments t USING(tournament_id)
                WHERE trade_id=? AND t.guild_id=?''',(trade_id,str(guild))).fetchone()
            if not trade or trade['kind']!='player' or trade['recipient_user_id']!=str(user):
                raise RuleError('Only the owner receiving this trade offer can accept or decline it.')
            if trade['status']!='pending':
                raise RuleError(f"This offer is already {trade['status']}.")
            if datetime.fromisoformat(trade['expires_at'])<=now:
                status,reason='expired','This trade offer expired. No Pokemon or points changed.'
            elif not accept:
                status,reason='declined','Trade declined. No Pokemon or points changed.'
            else:
                old=json.loads(trade['proposal_json'])
                try:
                    t=self.tournament(db,trade['tournament_id'],guild)
                    source=db.execute('SELECT team_id FROM tournament_teams WHERE tournament_team_id=?',
                        (trade['proposer_entry_id'],)).fetchone()
                    plan=self._trade_plan(db,t,trade['proposed_by'],[r['name'] for r in old['give']],
                        [r['name'] for r in old['want']],trade['recipient_entry_id'],source['team_id'])
                    self._same_trade(old,plan)
                except RuleError as error:
                    status,reason='invalid',str(error)
                else:
                    self._apply_trade(db,trade_id,plan,user,now)
                    return {'status':'completed','message':'Trade accepted. Both rosters and trade-point balances have been updated.'}
            db.execute('UPDATE trades SET status=?,reason=?,resolved_at=?,resolved_by=? WHERE trade_id=?',
                (status,reason,now.isoformat(),str(user),trade_id))
            self._announce(db,trade['tournament_id'],f'Trade #{trade_id} {status}. No Pokemon or trade points changed.')
            return {'status':status,'message':reason}

    def cancel_trade_delivery(self,trade_id,user):
        with self.db(True) as db:
            db.execute("UPDATE trades SET status='canceled',reason='Offer could not be delivered',resolved_at=? WHERE trade_id=? AND proposed_by=? AND status='pending'",
                (now_utc().isoformat(),trade_id,str(user)))

    def save_trade_message(self,trade_id,channel,message):
        with self.db(True) as db:
            db.execute('UPDATE trades SET channel_id=?,message_id=? WHERE trade_id=?',(str(channel),str(message),trade_id))

    def expire_trades(self,now=None):
        now=now or now_utc()
        with self.db(True) as db:
            for trade in db.execute("SELECT * FROM trades WHERE status='pending' AND expires_at<=?",(now.isoformat(),)).fetchall():
                db.execute("UPDATE trades SET status='expired',resolved_at=?,reason='Offer expired' WHERE trade_id=?",(now.isoformat(),trade['trade_id']))
                self._announce(db,trade['tournament_id'],f"Trade #{trade['trade_id']} expired. No Pokemon or trade points changed.")
