"""Read-preview, explicit approval, append-only updates, protected rollback."""
from contextlib import contextmanager
import hashlib
import json
import math
import threading
import time
import uuid
from .clients import PlexClient, QQClient, PlexError, SourceError
from .names import short_title, TITLE_POLICY
from .rename import RenamingMixin
from .daily import DailyMixin
from .metadata import prepare_catalog
from .match import Catalog, match
from .playlist_edits import available_members, available_track_ids, clear_generated_manual_edits
from .library_discovery import DISCOVERY_POLICY, discovery_min_tracks, prepare_discovery_sources

class SafetyError(ValueError): pass
class WorkflowPaused(Exception): pass

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def state_ids(state):return [str(x['id']) for x in state['items']]
def fingerprint(state):return digest({'title':state['title'],'summary':state.get('summary',''),'ids':state_ids(state)})
def track_fingerprint(t):return digest({k:t.get(k) for k in ('id','title','artist','album','duration','available','guid','paths')})


def mix_fingerprints(tracks, selected):
    return {str(t["id"]): track_fingerprint(t) for t in tracks
            if str(t["id"]) in selected and t.get("available", True)}


def verified_mix_ids(plan, tracks):
    """Publish the entire preview or stop. A cached catalog may predate new music."""
    ids = [str(row["id"]) for row in plan["items"]]
    selected = set(ids)
    expected = plan.get("track_fingerprints", {})
    current = mix_fingerprints(tracks, selected)
    if (not ids or len(ids) != len(selected)
            or any(not tid.isdigit() or tid not in current
                   or current[tid] != expected.get(tid) for tid in ids)):
        raise SafetyError("候选歌曲在预览后变化或不可用，未写入，请重新预览")
    return ids


def query_key(t):return digest({k:t.get(k) for k in ('title','artist','album','duration')})
def safe_error(exc):
    return str(exc)[:300] if isinstance(exc,(PlexError,SourceError,SafetyError)) else f'{type(exc).__name__}：操作失败；未自动重复写入，请检查环境或联系维护者'

SNAPSHOT_UNSAFE_STATUSES = frozenset(('prepared','uncertain','restoring'))

def _snapshot_created_at(row):
    try:
        value=float(row.get('created_at'))
        return value if math.isfinite(value) and value >= 0 else None
    except (TypeError,ValueError,OverflowError):
        return None

def _snapshot_stream(row):
    return str(row.get('category_id') or row.get('kind') or 'unknown')

def retain_snapshots(rows,referenced_ids,now,days=365,per_stream=50):
    """Bound completed history while preserving rollback and uncertain state."""
    referenced_ids={str(value) for value in referenced_ids or set() if value}
    cutoff=float(now)-max(0,int(days))*86400
    limit=max(0,int(per_stream))
    keep=set()
    completed={}
    for index,row in enumerate(rows or []):
        identifier=str(row.get('id') or '')
        created_at=_snapshot_created_at(row)
        if (identifier in referenced_ids or row.get('status') in SNAPSHOT_UNSAFE_STATUSES
                or created_at is None or created_at >= cutoff):
            keep.add(index)
        else:
            completed.setdefault(_snapshot_stream(row),[]).append((created_at,index))
    for stream_rows in completed.values():
        for _,index in sorted(stream_rows,key=lambda item:(-item[0],item[1]))[:limit]:
            keep.add(index)
    return [row for index,row in enumerate(rows or []) if index in keep]

class Engine(RenamingMixin, DailyMixin):
    def __init__(self,store,plex_factory=None,qq=None):
        clear_generated_manual_edits(store)
        self.store=store;self.gate=threading.Lock();self.job_gate=threading.Lock();self.stop=threading.Event();self.workflow_pause=threading.Event()
        self.plex_factory=plex_factory or (lambda cfg:PlexClient(cfg['plex_url'],cfg['plex_token'],store=self.store))
        self.qq=qq or QQClient();self.status_lock=threading.RLock();self.job={'running':False,'message':'尚未运行','error':''}

    @contextmanager
    def exclusive(self):
        if not self.gate.acquire(blocking=False):raise SafetyError('已有任务执行中，请等待完成')
        try:yield
        finally:self.gate.release()

    def signature(self):
        cfg=self.store.get('settings')
        return digest({'connection':[cfg.get(k) for k in ('plex_url','plex_token','section','account_label')],
                       'sources':[{k:v for k,v in s.items() if k!='approved'} for s in self.store.get('sources')],
                       'min_tracks':cfg.get('min_tracks',5),'overrides':self.store.get('overrides'),'title_policy':TITLE_POLICY,
                       'metadata_overrides':self.store.get('metadata_overrides',{}),'match_policy':'v0.1.3',
                       'discovery_policy':DISCOVERY_POLICY})
    def marker(self,cid):return f"[PCH:{self.store.get('installation_id')}:{cid}]"
    def progress(self,message):
        with self.status_lock:self.job['message']=message
        if runtime:=getattr(self,'profile_runtime',None):runtime.note_scheduler_progress()
    def workflow_progress(self,current,total):
        with self.status_lock:
            self.job['progress_current']=max(0,int(current or 0))
            self.job['progress_total']=max(0,int(total or 0))
        if runtime:=getattr(self,'profile_runtime',None):runtime.note_scheduler_progress()
    def _record_workflow_pause(self,kind,message):
        self.store.set('workflow_pause_state',{
            'active':True,'kind':kind if kind in ('preview','incremental') else 'preview',
            'message':str(message or '整理已暂停，已完成的资料已保存'),'updated_at':time.time(),
        })
    def _check_workflow_pause(self):
        if self.workflow_pause.is_set():
            message='整理已暂停，已完成的资料已保存'
            with self.status_lock:kind=str(self.job.get('kind') or 'preview')
            self._record_workflow_pause(kind,message)
            raise WorkflowPaused(message)
    def request_workflow_pause(self):
        with self.status_lock:
            running=bool(self.job.get('running'));kind=str(self.job.get('kind') or '')
            if not running or kind not in ('preview','incremental'):
                raise SafetyError('当前步骤不能暂停')
            self.workflow_pause.set()
            if hasattr(self,'single_pause'):self.single_pause.set()
            self.job['message']='正在暂停，当前步骤完成后保存进度'
        return {'message':'正在暂停，当前步骤完成后会保存进度'}
    def preview(self,force_sources=False):
        with self.exclusive():return self._preview(force_sources)

    def _preview(self,force_sources=False):
        self._check_workflow_pause()
        cfg=self.store.get('settings')
        if not cfg.get('plex_url') or not cfg.get('plex_token') or not cfg.get('section'):
            raise SafetyError('先配置Plex地址、Token和音乐资料库')
        self.progress('读取 Plex 音乐资料库（不写入）')
        p=self.plex_factory(cfg);identity=p.identity()
        tracks=p.tracks(cfg['section'])
        self._check_workflow_pause()
        if not tracks:raise SafetyError('Plex资料库没有曲目；不会清空已有分类')
        effective,audit=prepare_catalog(tracks,self.store.get('metadata_overrides',{}))
        self.store.set('metadata_audit',audit)
        catalog=Catalog(effective)
        available=available_track_ids(tracks)
        if hasattr(self.qq,'prepare_run'):self.qq.prepare_run(self.store,cfg.get('source_hours',24)*3600,force_sources,self.progress)
        tags=self.store.get('qq_tags',[]) or []
        if not tags:
            self.progress('读取 QQ 主题目录')
            tags=self.qq.tags()
            self._check_workflow_pause()
        sources,unavailable=prepare_discovery_sources(self.store.get('sources'),tags,self.store.get('managed'))
        self.store.set_many({'qq_tags':tags,'sources':sources,'theme_unavailable':unavailable})
        playlists=p.playlists();cache=self.store.get('cache');managed=self.store.get('managed');overrides=self.store.get('overrides')
        minimum_tracks=discovery_min_tracks(len(tracks))
        groups=[];covered=set();now=time.time();scope=self.daily_scope()
        active_sources=[src for src in self.store.get('sources') if src.get('enabled',True)]
        self.workflow_progress(0,len(active_sources))
        for source_index,src in enumerate(active_sources,1):
            self._check_workflow_pause()
            cid=src['id']; entry=cache.get(cid,{});error=''
            self.progress('检查分类来源：'+src['name'])
            source_sig=digest({k:v for k,v in src.items() if k not in ('approved','enabled')})
            changed_source=entry.get('source_signature') is not None and entry['source_signature']!=source_sig
            due=changed_source or not entry.get('data') or now-entry.get('fetched_at',0)>=cfg.get('source_hours',24)*3600
            # Failure backoff avoids hitting an unavailable upstream every page view.
            due=due and now-entry.get('last_attempt',0)>=600
            if force_sources or due:
                try:
                    data=self.qq.fetch(src)
                    if not data.get('tracks'):raise SourceError('来源没有曲目，保留旧数据')
                    entry={'data':data,'fetched_at':now,'last_attempt':now,'error':'','source_signature':source_sig}
                except Exception as exc:
                    entry={**entry,'last_attempt':now,'error':safe_error(exc)}
                cache[cid]=entry;self.store.set('cache',cache)
                self._check_workflow_pause()
            error=entry.get('error','')
            title=managed.get(cid,{}).get('title') or short_title(src['name']); desired=[];unmatched=[];matched_rows=[];blocked=[]
            if error:blocked.append('来源刷新失败（保留缓存但暂停写入）：'+error)
            if not entry.get('data'):blocked.append('尚未取得完整来源')
            if changed_source and entry.get('source_signature')!=source_sig:blocked.append('分类来源范围已变化，尚未成功读取新版范围')
            for q in entry.get('data',{}).get('tracks',[]):
                key=query_key(q);ov=overrides.get(key);r=match(q,catalog)
                if ov:
                    local=catalog.by_id.get(str(ov.get('id')))
                    if ov.get('id')=='skip':r={'status':'manual_skip','id':None,'candidates':[]}
                    elif local and local.get('available',True):r={'status':'manual_match','id':local['id'],'candidates':[]}
                    else:r={'status':'override_missing','id':None,'candidates':[]}
                row={**q,**r,'query_key':key}
                if r['id']:
                    desired.append(r['id'])
                    matched_rows.append({'source':q,'local':catalog.by_id[r['id']],'manual':bool(ov)})
                else:
                    row['candidate_details']=[catalog.by_id[k] for k in r['candidates'] if k in catalog.by_id]
                    unmatched.append(row)
            desired=available_members(desired,available)
            current=None;action='create';add=desired[:]
            record=managed.get(cid) or {}
            if record.get('machine') and record.get('machine')!=identity['machine']:
                blocked.append('托管歌单属于另一台 Plex 服务器，停止写入')
            if record.get('scope') and record.get('scope')!=scope:
                blocked.append('托管歌单属于另一个曲库范围，停止写入')
            if cid in managed:
                try:
                    current=p.playlist_state(managed[cid]['id'])
                    exists=set(state_ids(current));add=[k for k in desired if k not in exists]
                    expected_summary=self.marker(cid)+'\n由曲库有序管理；曲库整理会按已确认设置更新成员。'
                    actual=state_ids(current)
                    exact=(len(actual)==len(desired) and len(set(actual))==len(actual)
                           and set(actual)==set(desired))
                    action='update' if (not exact or current.get('title')!=title
                                        or current.get('summary','')!=expected_summary) else 'unchanged'
                except Exception as exc:
                    from .clients import PlexError, PlexNotFound
                    if isinstance(exc,PlexNotFound):
                        current=None;action='create';add=desired[:]
                    elif isinstance(exc,PlexError):raise
                    else:blocked.append('读取程序管理歌单失败：'+safe_error(exc))
            elif any(x.get('title')==title for x in playlists):
                blocked.append('已存在同名未托管歌单：不会接管或覆盖')
            if len(desired)<minimum_tracks:blocked.append('本地可靠匹配不足最低歌曲数；不创建稀疏或空歌单')
            covered.update(desired)
            groups.append({'id':cid,'title':title,'kind':src['kind'],'source_title':entry.get('data',{}).get('title',''),
                           'fetched_at':entry.get('fetched_at'), 'origins':entry.get('data',{}).get('origins',[]) or [{'title':entry.get('data',{}).get('title',''),'url':entry.get('data',{}).get('url','')}],
                           'total':len(entry.get('data',{}).get('tracks',[])),'matched':len(desired),'desired':desired,'add':add,
                           'unmatched':unmatched,'matched_rows':matched_rows,'action':action,'blocked':blocked,'before':current,
                           'approved':src.get('approved',False),'reference_count':entry.get('data',{}).get('reference_count',len(entry.get('data',{}).get('origins',[])))})
            self.workflow_progress(source_index,len(active_sources))
        self._check_workflow_pause()
        plan={'id':uuid.uuid4().hex,'created_at':time.time(),'signature':self.signature(),'machine':identity['machine'],
              'discovery_policy':DISCOVERY_POLICY,
              'library_count':len(tracks),'discovery_threshold':minimum_tracks,
              'covered':len(covered),'coverage':round(100*len(covered)/len(tracks),2),
              'unclassified':[t for t in tracks if t['id'] not in covered],'groups':groups,
              'track_fingerprints':{t['id']:track_fingerprint(t) for t in tracks},'applied':False,
              'metadata_review_count':sum(t['_metadata_blocked'] for t in effective)}
        self.store.set('catalog',tracks);self.store.set('plan',plan)
        self.store.log(f"预览完成：Plex {len(tracks)} 首；{len(groups)} 个分类；覆盖 {len(covered)} 首（可能有暂停项）；尚未写入")
        self.progress('预览已完成；点击查看匹配详情，确认后才写入Plex')
        return plan

    def apply(self,plan_id,automatic=False):
        with self.exclusive():return self._apply(plan_id,automatic)

    def _apply(self,plan_id,automatic=False):
        plan=self.store.get('plan');cfg=self.store.get('settings')
        if not plan or plan.get('id')!=plan_id or plan.get('signature')!=self.signature():raise SafetyError('配置或预览已变化，请重新生成预览')
        if plan.get('discovery_policy')!=DISCOVERY_POLICY:raise SafetyError('歌单发现规则已更新，请重新分析曲库')
        if plan.get('applied'):raise SafetyError('该预览已经确认过，请生成新预览')
        if time.time()-plan['created_at']>1800:raise SafetyError('预览超过30分钟，请重新预览')
        p=self.plex_factory(cfg)
        if p.identity()['machine']!=plan['machine']:raise SafetyError('Plex服务器身份变化，停止写入')
        # Refresh real metadata before any mutation. Do not trust old ratingKeys blindly.
        fresh={t['id']:track_fingerprint(t) for t in p.tracks(cfg['section'])}
        sources=self.store.get('sources');source_map={s['id']:s for s in sources}
        managed=self.store.get('managed');result={'written':0,'unchanged':0,'skipped':0,'errors':[],'retryable_errors':[],'conflicts':[],'added_ids':[]}
        minimum_tracks=discovery_min_tracks(plan.get('library_count',0))
        for g in plan['groups']:
            src=source_map.get(g['id']);cid=g['id']
            if not src or not src.get('enabled',True) or automatic and not src.get('approved'):
                result['skipped']+=1;continue
            if g['blocked']:
                if automatic:
                    message=g['title']+'：'+'；'.join(g['blocked'])
                    result['errors'].append(message);result['conflicts'].append(message)
                result['skipped']+=1;continue
            if cid not in managed and not g.get('before') and len(g.get('desired') or [])<minimum_tracks:
                result['skipped']+=1;continue
            if any(fresh.get(k)!=plan['track_fingerprints'].get(k) for k in g['desired']):
                message=g['title']+'：Plex曲目在预览后变化，请重新预览'
                result['errors'].append(message);result['conflicts'].append(message);continue
            before=g.get('before')
            snap={'id':uuid.uuid4().hex,'category_id':cid,'title':g['title'],'created_at':time.time(),'status':'prepared','before':before,'after':None,'add':g['add'],'marker':self.marker(cid),'plan_id':plan_id,
                  'machine':plan['machine'],'scope':self.daily_scope()}
            self._save_snapshot(snap)
            try:
                from .managed_playlist_sync import ManagedPlaylistTarget, reconcile_managed_playlist
                scope=self.daily_scope();record=dict(managed.get(cid) or {})
                if record:
                    record.setdefault('machine',plan['machine']);record.setdefault('scope',scope)
                target=ManagedPlaylistTarget(
                    category_id=cid,title=g['title'],marker=self.marker(cid),member_ids=tuple(g['desired']),
                    machine=plan['machine'],scope=scope,
                    description='由曲库有序管理；曲库整理会按已确认设置更新成员。',
                )
                reconciled=reconcile_managed_playlist(p,target,record or None,adopt_existing=bool(record))
                after=dict(reconciled.playlist)
                snap.update(status='applied',after=after)
                self._save_snapshot(snap)
                managed[cid]={'id':after['id'],'fingerprint':fingerprint(after),'snapshot_id':snap['id'],'title':after['title'],'count':len(after.get('items',[])),
                              'machine':plan['machine'],'scope':scope,'marker':self.marker(cid)}
                self.store.set('managed',managed);src['approved']=True
                from .playlist_sync import supersede_unresolved_snapshots
                supersede_unresolved_snapshots(self.store,cid,snap['id'])
                if reconciled.status=='unchanged':result['unchanged']+=1
                else:result['written']+=1
                result['added_ids'].extend(reconciled.added_member_ids)
                runtime=getattr(self,'profile_runtime',None)
                if reconciled.status!='unchanged' and runtime is not None and runtime.registry.get(self.store.profile_id).get('kind')=='owner':
                    from .library_sharing import queue_owner_revision
                    queue_owner_revision(runtime,self.store.profile_id,cid,'publish',managed[cid])
            except Exception as exc:
                from .clients import PlexError
                retryable=isinstance(exc,PlexError)
                message=g['title']+'：'+safe_error(exc)
                snap.update(status='retryable' if retryable else 'conflict',error=safe_error(exc));self._save_snapshot(snap)
                result['errors'].append(message)
                result['retryable_errors' if retryable else 'conflicts'].append(message)
        result['added_ids']=list(dict.fromkeys(result['added_ids']))
        self.store.set('sources',sources);plan['applied']=True;plan['result']=result;self.store.set('plan',plan)
        self.store.log(f"写入结果：成功{result['written']}项，不变{result['unchanged']}项，跳过{result['skipped']}项，失败{len(result['errors'])}项")
        return result

    def _save_snapshot(self,snapshot):
        rows=self.store.get('snapshots');found=False
        for i,r in enumerate(rows):
            if r['id']==snapshot['id']:rows[i]=snapshot;found=True;break
        if not found:rows.append(snapshot)
        referenced=set()
        for key in ('managed','daily_managed','retired_managed','smart_mix_managed'):
            values=self.store.get(key,{}) or {}
            if isinstance(values,dict) and 'snapshot_id' in values:
                records=(values,)
            elif isinstance(values,dict):
                records=values.values()
            elif isinstance(values,list):
                records=values
            else:
                records=()
            for record in records:
                if isinstance(record,dict) and record.get('snapshot_id'):
                    referenced.add(str(record['snapshot_id']))
        rows=retain_snapshots(rows,referenced,time.time())
        self.store.set('snapshots',rows)

    def restore(self,snapshot_id):
        with self.exclusive():
            rows=self.store.get('snapshots');snap=next((r for r in rows if r['id']==snapshot_id),None)
            if not snap or snap['status']!='applied':raise SafetyError('只能恢复已成功完成的写入快照')
            if snap.get('kind')=='daily':return self._restore_daily_snapshot(snap)
            if snap.get('kind')=='smart_mix':
                from .smart_mix_web import restore_smart_mix
                return restore_smart_mix(self,snap)
            cid=snap['category_id'];managed=self.store.get('managed')
            if cid not in managed or managed[cid]['snapshot_id']!=snapshot_id:raise SafetyError('不是该分类最近一次写入，请先恢复更新的快照')
            if snap.get('kind')=='rename':return self._restore_name_snapshot(snap,managed)
            p=self.plex_factory(self.store.get('settings'));after=p.playlist_state(managed[cid]['id'])
            if fingerprint(after)!=fingerprint(snap['after']) or self.marker(cid) not in after.get('summary',''):
                raise SafetyError('当前歌单与快照不同，可能有手工修改；拒绝覆盖')
            snap['status']='restoring';self._save_snapshot(snap)
            try:
                if snap['before'] is None:
                    p.delete_playlist(after['id']);del managed[cid]
                else:
                    before=snap['before'];n=len(before['items'])
                    if state_ids(after)[:n]!=state_ids(before):raise SafetyError('不是安全的追加记录，拒绝恢复')
                    p.remove_items(after['id'],[x['item_id'] for x in after['items'][n:]])
                    current=p.playlist_state(after['id'])
                    if fingerprint(current)!=fingerprint(before):raise SafetyError('恢复回读不一致')
                    prior=next((r for r in reversed(rows) if r['id']!=snapshot_id and r['category_id']==cid and r['status']=='applied'),None)
                    managed[cid]={'id':current['id'],'fingerprint':fingerprint(current),'snapshot_id':prior['id'] if prior else '', 'title':current['title']}
                self.store.set('managed',managed);snap['status']='restored';self._save_snapshot(snap)
                src=self.store.get('sources')
                for s in src:
                    if s['id']==cid:s['approved']=False
                self.store.set('sources',src);self.store.set('plan',None)
                self.store.log('已恢复并暂停该分类自动写入：'+snap['title']);return {'message':'已恢复；该分类需重新预览确认才会再次自动写入'}
            except Exception as exc:
                snap.update(status='uncertain',error=safe_error(exc));self._save_snapshot(snap)
                raise SafetyError('恢复结果待人工核对；不会继续自动写入') from None

    def auto(self):
        with self.exclusive():
            plan=self._preview(False);return self._apply(plan['id'],True)

    def start_job(self,kind,**kwargs):
        with self.status_lock:
            if (self.job['running'] or self.gate.locked()
                    or not self.job_gate.acquire(blocking=False)):
                raise SafetyError('已有任务在执行，请等完成')
            try:
                self.workflow_pause.clear()
                if hasattr(self,'single_pause'):self.single_pause.clear()
                self.store.set('workflow_pause_state',None)
                if kind=='preview':self.store.set('plan',None)
                self.job={'running':True,'kind':kind,'message':'任务开始','error':'','started_at':time.time(),'progress_current':0,'progress_total':0}
            except Exception:
                self.job_gate.release()
                raise
        def work():
            try:
                if kind=='preview':
                    if hasattr(self,'analyze_library'):self.analyze_library(kwargs.get('force_sources',False))
                    else:self.preview(kwargs.get('force_sources',False))
                elif kind=='apply':self.apply(kwargs['plan_id'])
                elif kind=='workflow_apply':self.apply_workflow(
                    kwargs['theme_plan_id'],kwargs['base_plan_id'],kwargs.get('selected_ids') or [])
                elif kind=='restore':self.restore(kwargs['snapshot_id'])
                elif kind=='auto':self.auto()
                elif kind=='name_preview':self.preview_names()
                elif kind=='name_apply':self.apply_names(kwargs['plan_id'])
                elif kind=='daily_preview':self.preview_daily(force_full=bool(kwargs.get('force_full')))
                elif kind=='daily_apply':self.publish_daily(kwargs['plan_id'])
                elif kind=='daily_auto':self.daily_auto()
                elif kind=='incremental':self.refresh_new_tracks()
                elif kind=='daily_repair':self.repair_daily(kwargs['snapshot_id'])
                elif kind=='base_preview':self.preview_base()
                elif kind=='base_apply':self.apply_base(kwargs['plan_id'])
                elif kind=='single_check':self.check_single_connection()
                elif kind=='single_enrich':self.enrich_singles()
                elif kind=='external_import':self.external.import_source(value=kwargs.get('value'),filename=kwargs.get('filename'),content=kwargs.get('content'))
                elif kind=='external_refresh':self.external.refresh(
                    str(kwargs.get('source_id') or ''), force=bool(kwargs.get('force')),
                    bypass_retry=bool(kwargs.get('bypass_retry')),
                )
                elif kind=='external_publish':self.external.publish(str(kwargs.get('source_id') or ''),str(kwargs.get('title') or ''),str(kwargs.get('expected_revision') or ''))
                elif kind=='external_confirm':self.external.confirm(str(kwargs.get('source_id') or ''),str(kwargs.get('track_key') or ''),dict(kwargs.get('choice') or {}))
                elif kind=='external_delete':self.external.remove(str(kwargs.get('source_id') or ''),str(kwargs.get('confirm_title') or ''))
                else:raise SafetyError('未知任务')
                if kind in ('preview','incremental'):
                    with self.status_lock:
                        self._check_workflow_pause()
                        if kind!='incremental':self.job['message']='任务完成，请查看预览或写入结果'
                        self.job['running']=False;self.job['finished_at']=time.time()
                elif kind!='incremental':self.progress('任务完成，请查看预览或写入结果')
            except WorkflowPaused as exc:
                with self.status_lock:
                    self.job['message']=str(exc);self.job['error']='';self.job['running']=False;self.job['finished_at']=time.time()
            except Exception as exc:
                with self.status_lock:
                    self.job['error']=safe_error(exc);self.job['running']=False;self.job['finished_at']=time.time()
                self.store.log(safe_error(exc),'error')
            finally:
                finished_at=time.time()
                try:self.store.set('last_run',finished_at)
                finally:
                    with self.status_lock:self.job['running']=False;self.job['finished_at']=finished_at
                    self.job_gate.release()
        try:
            threading.Thread(target=work,daemon=True,name='playlist-job').start()
        except Exception:
            with self.status_lock:self.job['running']=False
            self.job_gate.release()
            raise
        return {'message':'已开始，在页面查看进度'}
