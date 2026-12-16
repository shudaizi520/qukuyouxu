"""Resolve library discovery topics against the current QQ category directory."""
from copy import deepcopy
import uuid
from .match import normalize

TOPICS=[
 {'key':'internet','name':'网络热歌','aliases':['网络歌曲','网络热歌','抖音热门'],'dimension':'主题'},
 {'key':'ktv','name':'KTV金曲','aliases':['KTV金曲','KTV'],'dimension':'主题'},
 {'key':'show','name':'综艺现场','aliases':['综艺'],'dimension':'主题','derived':True},
 {'key':'film','name':'影视金曲','aliases':['影视','影视原声'],'dimension':'主题'},
 {'key':'duet','name':'合唱精选','aliases':['合唱','对唱'],'dimension':'主题','derived':True},
 {'key':'drive','name':'开车精选','aliases':['开车','驾车','车载'],'dimension':'场景'},
 {'key':'sport','name':'运动精选','aliases':['运动'],'dimension':'场景'},
 {'key':'work','name':'工作陪伴','aliases':['学习工作','工作','学习'],'dimension':'场景'},
 {'key':'sleep','name':'睡前舒缓','aliases':['睡前'],'dimension':'场景'},
 {'key':'sad','name':'伤感情歌','aliases':['伤感'],'dimension':'心情'},
 {'key':'heal','name':'治愈陪伴','aliases':['治愈'],'dimension':'心情'},
 {'key':'sweet','name':'甜蜜情歌','aliases':['甜蜜','甜蜜情歌'],'dimension':'心情'},
]
BY_KEY={x['key']:x for x in TOPICS}
DEFAULT_THEME={'enabled':True,'selected':[x['key'] for x in TOPICS],
               'max_pages':3,'page_size':20,'min_pages':2,'plateau_pages':2,'source_days':7}
ALIASES={'drive':['开车提神'],'work':['工作专注'],'heal':['治愈精选'],
         'internet':['网络歌曲精选'],'sport':['运动节奏']}

def theme_key(source,tags=()):
    key=source.get('theme_key')
    if key in BY_KEY:return key
    name=normalize(source.get('name'))
    tag=next((t for t in tags if str(t.get('id'))==str(source.get('value'))),{}) if source.get('kind')=='qq_category' else {}
    tag_name=normalize(tag.get('name'))
    for item in TOPICS:
        names=[item['name']]+item['aliases']+ALIASES.get(item['key'],[])
        if name in {normalize(x) for x in names} or tag_name and tag_name in {normalize(x) for x in item['aliases']}:
            return item['key']
    return None


def provision_sources(current,tags,selected):
    """Exact live taxonomy IDs only; retain existing sources and managed IDs."""
    out=deepcopy(current);missing=[]
    for key in selected:
        if key not in BY_KEY:continue
        item=BY_KEY[key]
        existing=next((s for s in out if theme_key(s,tags)==key),None)
        resolved=next((t for alias in item['aliases'] for t in tags if normalize(t.get('name'))==normalize(alias)),None)
        if existing:
            # Keep explicit seed playlists and their owned ID; enrich from a real topic directory.
            # An explicitly disabled existing source stays disabled, not resurrected.
            if existing.get('theme_key') is None:existing['theme_key']=key
            if existing.get('kind')=='qq_playlist':
                if resolved:existing['theme_category_id']=str(resolved['id'])
                else:
                    existing.pop('theme_category_id',None)
                    if not item.get('derived'):missing.append(key)
            continue
        if resolved:
            src={'id':uuid.uuid4().hex,'kind':'qq_category','value':str(resolved['id']),
                 'name':item['name'],'enabled':True,'approved':False,'limit':20,
                 'theme_key':key,'theme_generated':True}
        elif item.get('derived'):
            src={'id':uuid.uuid4().hex,'kind':'local_theme','value':key,'name':item['name'],
                 'enabled':True,'approved':False,'theme_key':key,'theme_generated':True}
        else:missing.append(key);continue
        if len(out)>=40:missing.append(key);continue
        if any(s.get('name')==src['name'] for s in out):missing.append(key);continue
        out.append(src)
    return out,missing
