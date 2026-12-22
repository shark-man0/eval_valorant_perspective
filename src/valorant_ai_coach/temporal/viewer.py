"""Local-only development timeline viewer referencing the original recording."""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import secrets
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, urlsplit

from .application import VERSION
from .map_display import load_map_display
from .map_timeline_report import load_map_timeline
from .replay import SourcePolicy, file_sha, read_json

HTML = r"""<!doctype html><html lang="ja"><meta charset="utf-8">
<title>共通タイムライン — 開発用</title><style>
body{font:15px system-ui;
margin:24px;
background:#101820;
color:#e8edf2}
main{display:grid;
grid-template-columns:minmax(360px,1fr) minmax(360px,1fr);
gap:20px}
video{width:100%;
background:#000}canvas{width:100%;
height:96px;
cursor:crosshair}
button,select,input{padding:8px;
margin:4px;
background:#263645;
color:#fff;
border:1px solid #6c7d8c}
input[type=range]{width:95%}pre{white-space:pre-wrap;
overflow-wrap:anywhere;
max-height:400px;
overflow:auto}
.muted{color:#bbc6d0}a{color:#86ccff}details{border-top:1px solid #415263;
padding:8px}
#mapTrack{height:auto;aspect-ratio:8/7;background:#17232e;cursor:default;border-radius:8px}
#mapTrackStatus{min-height:1.5em;font-weight:600}
.map-legend{display:flex;flex-wrap:wrap;gap:14px;color:#bbc6d0;margin:8px 0}
.map-legend span::before{content:var(--symbol,'●');margin-right:5px;color:var(--dot)}
.error{color:#ff8f8f}@media(max-width:850px){main{display:block}}
</style><h1>共通タイムライン <small>開発用</small></h1>
<p class="muted">推定・候補を含みます。灰色はUNKNOWN。元の未編集録画を参照します。</p>
<p id="summary">読み込み中…</p><canvas id="chart" width="1600" height="96"></canvas>
<p class="muted">上段：Round／中段：本人／下段：カメラ。クリックで時刻選択。</p>
<label>Round候補 <select id="round"><option value="">全体</option></select></label>
<label>イベント候補 <select id="jump"><option value="">選択</option></select></label>
<label>時刻（秒）<input id="time" type="number" min="0" value="0"></label>
<button id="go">移動</button><button id="prev">前の秒</button><button id="next">次の秒</button>
<input id="slider" aria-label="試合の時刻" type="range" min="0" value="0">
<main><section><h2 id="state"></h2><p id="coverage"></p>
<video id="video" controls preload="metadata"></video>
<p id="playback" class="muted"></p>
<h3>表示中のHUD候補（本人への帰属は未確定）</h3><pre id="hud"></pre>
<h3>HUDの表示状況（ゲーム状態とは別の観測）</h3><pre id="visibility"></pre>
<h3>視点対象・スキル構成の照合候補</h3><pre id="viewedIdentity"></pre>
<h3>簡易Round境界候補</h3><pre id="visualRound"></pre>
<h3>Map・Zone候補</h3><pre id="map"></pre>
</section><section><section id="recorderMap" hidden><h2>録画者の位置・軌跡候補</h2>
<div id="mapControls" hidden><label>Map出力 <select id="mapMode">
<option value="recovered">欠測回復後</option><option value="standard">標準出力</option>
<option id="trackedMode" value="tracked" hidden disabled>複数マーカー追跡</option>
</select></label><button id="nextRecovery">次の回復地点</button></div>
<button id="nextMapUnknown">次のUNKNOWN</button>
<p id="mapTrackStatus" aria-live="polite"></p><canvas id="mapTrack" width="640" height="560"
aria-label="実マップと直近10秒の観測点、観測エッジ、Named Zone"></canvas>
<div class="map-legend"><span style="--dot:#fadc97">この秒の本人選択候補</span>
<span style="--dot:#fadc97;--symbol:'○'">本人未選択の補助観測</span>
<span style="--dot:#90bdcb;--symbol:'━'">直近10秒の観測間の接続</span>
<span style="--dot:#6fd4ad;--symbol:'□'">Named Zone候補</span></div>
<p id="mapEvidenceStatus" class="muted"></p>
<p id="mapReferenceStatus" class="muted"></p></section>
<h2>イベント候補</h2><div id="events"></div>
<details><summary>状態・不確実性・native参照</summary><pre id="detail"></pre></details>
<details open><summary>根拠を選択</summary><select id="evidence"></select>
<pre id="raw"></pre></details>
<details><summary>下流レビューと評価エンジンへの受け渡し</summary>
<pre id="evaluation"></pre><h3>選択したMap方式の評価・取得率・根拠</h3>
<pre id="mapAssessment"></pre></details>
<p><a id="json">JSON出力</a> / <a id="csv">CSV出力</a></p>
</section></main><script>
const token=location.pathname.split('/')[1], base='/'+token;

const el=id=>document.getElementById(id);
let overview,selected=0,request=0,roundFilter='';

async function api(path){const r=await fetch(base+path);
if(!r.ok)throw Error(await r.text());
return r.json()}
const fmt=value=>JSON.stringify(value,null,2);

const colors={BUY:'#dcb74e',ACTIVE:'#4dba94',ENDED:'#dd7777',ALIVE:'#4dba94',
DEAD:'#dd7777',DOWNED:'#cf8ddd',SELF:'#4dba94',SPECTATOR:'#e7a56f',REMOTE:'#749ee8'};

const atlasImages=new Map();
function getAtlas(asset){
const sha=asset.reference_sha256;
if(!atlasImages.has(sha)){
const img=new Image();
img.src=base+'/api/recorder-map/atlas?sha='+encodeURIComponent(sha);
atlasImages.set(sha,img.decode().then(()=>img).catch(()=>null));
}
return atlasImages.get(sha);
}
const sameAtlas=(a,b)=>a.map_id===b?.map_id&&a.reference_sha256===b?.reference_sha256;
function zoneName(name,mapName){
const prefix=mapName.toLowerCase()+'_';
return (name.startsWith(prefix)?name.slice(prefix.length):name).replaceAll('_',' ');
}

async function drawRecorderMap(windowRows,requestId){
const last=windowRows.at(-1);
const current=last.recorder_map_observations;
const prior=windowRows.flatMap(r=>r.recorder_map_observations);
const mapPoint=current.at(-1)||prior.at(-1)||
(overview.recorder_map_atlases.length===1?overview.recorder_map_atlases[0]:null);
const c=el('mapTrack'),g=c.getContext('2d'),pad=15;
g.clearRect(0,0,c.width,c.height);
const status=el('mapTrackStatus'),reference=el('mapReferenceStatus');
const evidence=el('mapEvidenceStatus');
reference.textContent='';
evidence.textContent='';
if(!mapPoint||current.some(p=>!sameAtlas(p,mapPoint))){
status.textContent=mapPoint?'UNKNOWN · 複数のMap参照候補を検出':'UNKNOWN · この秒の位置候補なし';
return;
}
const mapName=overview.recorder_map_names[mapPoint.map_id]||mapPoint.map_id;
const activeZones=new Set(current.map(p=>p.zone_candidate).filter(Boolean));
const zoneLabels=[...activeZones].map(z=>zoneName(z,mapName)).join('・');
const selectedPoints=current.filter(p=>p.kind==='selected');
const witnessCount=current.length-selectedPoints.length;
status.textContent=mapName+' · '+(selectedPoints.length?
  '本人選択候補 '+selectedPoints.length+'点':'本人位置 UNKNOWN');
const residuals=selectedPoints.map(p=>p.fit_residual_p95_reference_px).filter(Number.isFinite);
const evidenceParts=[];
if(witnessCount)evidenceParts.push('補助観測 '+witnessCount+'点');
if(selectedPoints.length){
  evidenceParts.push('直接校正 '+selectedPoints.filter(p=>!p.alignment_recovery).length+'点');
  evidenceParts.push('校正回復 '+selectedPoints.filter(p=>p.alignment_recovery).length+'点');
}
if(residuals.length){
  evidenceParts.push('校正残差 P95 最大 '+Math.max(...residuals).toFixed(1)+' 参照px');
}
evidenceParts.push(zoneLabels?'Named Zone候補 '+zoneLabels:'Named Zone UNKNOWN');
evidence.textContent=evidenceParts.join(' · ');
const points=prior.filter(p=>sameAtlas(p,mapPoint));
const edges=windowRows.flatMap(r=>r.native_edges_ending_here);
const asset=overview.recorder_map_atlases.find(m=>sameAtlas(m,mapPoint));
const atlas=asset?await getAtlas(asset):null;
if(requestId!==request)return;
if(!atlas&&!points.length)return;
const xs=points.map(p=>p.map_reference_px[0]),ys=points.map(p=>p.map_reference_px[1]);
const xmin=atlas?0:Math.min(...xs),ymin=atlas?0:Math.min(...ys);
const w=atlas?asset.size[0]:Math.max(12,Math.max(...xs)-xmin);
const h=atlas?asset.size[1]:Math.max(12,Math.max(...ys)-ymin);
const scale=Math.min((c.width-pad*2)/w,(c.height-pad*2)/h);
const toCanvas=([x,y])=>[(c.width-w*scale)/2+(x-xmin)*scale,(c.height-h*scale)/2+(y-ymin)*scale];
reference.textContent=atlas?'照合済み参照マップ。線は取得済み観測点の接続です。':
'参照画像なし。観測点を相対表示しています。';
if(atlas){
g.drawImage(atlas,...toCanvas([0,0]),w*scale,h*scale);
for(const [name,ring] of Object.entries(asset.zones)){
const active=activeZones.has(asset.zone_aliases?.[name]??name);
g.beginPath();g.moveTo(...toCanvas(ring[0]));
for(const p of ring.slice(1))g.lineTo(...toCanvas(p));
g.closePath();g.lineWidth=active?2:1;
g.strokeStyle=active?'#6fd4ad':'#6fd4ad66';
if(active){g.fillStyle='#6fd4ad38';g.fill()}
g.stroke();}
}
const keys=new Set(points.map(p=>p.sample.sample_sha256));
g.strokeStyle='#90bdcb';g.lineWidth=2;
for(const [a,b] of edges){
if(!keys.has(a.sample.sample_sha256)||!keys.has(b.sample.sample_sha256))continue;
g.beginPath();g.moveTo(...toCanvas(a.map_reference_px));
g.lineTo(...toCanvas(b.map_reference_px));g.stroke()}
const now=new Set(current.map(p=>p.sample.sample_sha256));
for(const p of points){
const here=now.has(p.sample.sample_sha256);
const color=here?'#fadc97':'#9db7c9';
g.beginPath();g.arc(...toCanvas(p.map_reference_px),here?4:2.5,0,2*Math.PI);
if(p.kind==='selected'){g.fillStyle=color;g.fill()}
else{g.strokeStyle=color;g.lineWidth=1.5;g.stroke()}}
}

function allowed(row){return !roundFilter || row.round_candidates.includes(Number(roundFilter))}
function draw(){const c=el('chart'),g=c.getContext('2d');
g.fillStyle='#39434d';
g.fillRect(0,0,c.width,c.height);

overview.seconds.forEach((r,i)=>{['round_state','life_state','camera_state'].forEach((d,j)=>{
g.fillStyle=allowed(r)?(colors[r[d]]||'#66717c'):'#27323c';

g.fillRect(i*c.width/overview.seconds.length,j*32,Math.max(1,c.width/overview.seconds.length),30)})});

g.fillStyle='#fff';
g.fillRect(selected*c.width/overview.seconds.length,0,2,96)}
async function evidence(seek=false){if(!el('evidence').value){el('raw').textContent='根拠なし';
return}
const row=await api('/api/evidence?id='+encodeURIComponent(el('evidence').value));
el('raw').textContent=fmt(row);
if(seek){const s=row.sample,parts=s.native_time_base.split('/').map(Number);
const second=s.native_pts_tick*parts[0]/(parts[1]||1)-overview.native_origin_seconds;
const v=el('video'),offset=v.seekable.length?v.seekable.start(0):0;
if(Number.isFinite(second)&&second>=0&&second<=Number(overview.duration_float_seconds))
v.currentTime=offset+second}}
async function select(second,seek=true){
second=Math.max(0,Math.min(overview.seconds.length-1,Math.floor(second)));

selected=second;
el('time').value=second;
el('slider').value=second;
draw();
const current=++request;

const row=await api('/api/second?n='+second);
if(current!==request)return;

if(seek){const v=el('video');
const offset=v.seekable.length?v.seekable.start(0):0;
v.currentTime=offset+second}
el('state').textContent=second+'秒  Round '+(row.round_number.value??'?')+
' / '+row.round_state.value+
' / '+row.life_state.value+' / '+row.camera_state.value;

el('coverage').textContent=(row.observation_present?'映像観測あり（サンプル点のみ）':'未観測')+
' — '+row.uncertainty;

const hudReasons={unconfigured_reader_or_roi:'読取器未設定',geometry_unsupported:'HUD配置未確認',
unread_or_unaccepted:'読取不能',reader_error:'読取器エラー'};
el('hud').textContent=Object.entries(row.hud_observations).map(([key,value])=>
key+': '+(value.candidates.length?Array.from(new Set(value.candidates.map(c=>
JSON.stringify(c.value)+(c.current_weapon_selection==='UNKNOWN'?'〔選択中の武器は未確定〕':'')+
(c.roi_geometry_qualification==='unqualified_fixed_profile'?'〔固定ROI・配置未資格〕':''))))
.join(' / ')+'（表示値の候補）':'UNKNOWN'+
((value.unavailable_reasons||[]).length?'（'+Array.from(new Set(value.unavailable_reasons.map(r=>
hudReasons[r.reason]||'読取不能'))).join(' / ')+'）':''))).join('\n');
const map=row.map_observations;
const visibility=row.hud_visibility_observations;
const visibilityNames={BUY_MENU:'購入メニュー候補',TRACKER:'Trackerウィンドウ候補'};
el('visibility').textContent=visibility?.analysis_present?
(visibility.candidates.length?Array.from(new Set(visibility.candidates.map(c=>
visibilityNames[c.kind]||c.kind))).join(' / '):'UNKNOWN（確認処理あり・対象表示を特定できず）')+
'\n生死・視点・Roundの根拠には使用しません':'NOT_ANALYSED（表示状況の観測なし）';
el('viewedIdentity').textContent=(row.viewed_identity_observations||[]).length?
fmt(row.viewed_identity_observations.map(v=>({
viewed_agent_candidates:(v.viewed_agent_candidates||[]).filter(c=>c.score>=.40),
portrait_candidates:(v.portrait_candidate?.agent_candidates||[]).filter(c=>c.score>=.50),
recorder_anchor_present:Boolean(v.recording_player_anchor),
ability_relation:v.agent_signature_relation,report_display:v.report_display_change,
reason:v.reason,evidence_refs:v.evidence_ids
})))+'\n同じエージェントでも本人とは確定しません':'NOT_ANALYSED（複合視覚観測なし）';
el('visualRound').textContent=(row.round_visual_candidates||[]).length?
fmt(row.round_visual_candidates):'この秒に候補なし（境界不在の証明ではありません）';
el('map').textContent='Map名: '+
(map.map_name_candidates.length?fmt(map.map_name_candidates):'UNKNOWN')+
'\n位置候補: '+map.position_candidates.length+' / 本人対応候補: '+
map.current_self_position_candidates.length+'\n研究用本人位置仮説（本人未確定）: '+
(map.provisional_recorder_position_hypotheses||[]).length+
'\n現在視点の位置仮説（本人未確定）: '+(map.research_view_position_hypotheses||[]).length+
'\nMap対応候補（順位・本人所有未確定）: '+
(map.research_map_correspondence_hypotheses||[]).length+
' / 本人role候補を含む数: '+
(map.research_map_correspondence_hypotheses||[]).filter(h=>
(h.role_hypotheses||[]).includes('RECORDER_SELF')).length+
'\nZone候補: '+map.zone_candidates.length+
' '+Array.from(new Set(map.zone_candidates.map(c=>
c.label_text||c.zone_name||c.zone||'?'))).join(' / ')+
'\n座標候補（未対応は画像座標）: '+fmt(map.position_candidates.slice(0,12).map(c=>
c.map_position_norm||c.center_frame_px||'UNKNOWN'))+
'\n同appearance代替があるnative仮説: '+(map.correspondence_reviews||[]).filter(
r=>r.provisional_highlight_ambiguous).length+'（本人確定には使いません）'+
'\n移動候補: '+map.movement_candidates.length+'（未取得区間は移動と解釈しません）';

if(overview.recorder_map){
const mode=el('mapMode').value;
const assessment=await api('/api/map-analysis?mode='+mode);
if(current!==request)return;
el('mapAssessment').textContent=fmt(assessment);
const windowRows=await api('/api/recorder-map?n='+second+'&mode='+mode);
if(current!==request)return;
el('recorderMap').hidden=false;
el('nextMapUnknown').disabled=!mapJump(mode,false);
el('nextRecovery').disabled=!mapJump('recovered',true);
await drawRecorderMap(windowRows,current);
if(current!==request)return;}

el('detail').textContent=fmt(row);
el('evidence').replaceChildren();

row.evidence_refs.forEach(id=>{const o=document.createElement('option');
o.value=id;
o.textContent=id;
el('evidence').append(o)});

await evidence();
el('events').replaceChildren();

for(const id of row.event_candidates){const event=await api('/api/event?id='+id);
const p=document.createElement('p');

p.textContent=event.kind+' 候補 ['+event.lower_timestamp.toFixed(3)+', '+
event.upper_timestamp.toFixed(3)+']秒';
const membership=event.round_membership;
if(membership){
const numbers=values=>values.length?values.join(' / '):'不明';
p.textContent+=' ｜所属Round候補 '+numbers(membership.candidates)+
'（前 '+numbers(membership.source.candidates)+' → 後 '+
numbers(membership.destination.candidates)+'）';
}
el('events').append(p)}
if(!row.event_candidates.length)el('events').textContent='この秒に候補なし（イベント不在の証明ではありません）'}
el('go').onclick=()=>select(Number(el('time').value));
el('prev').onclick=()=>select(selected-1);

el('next').onclick=()=>select(selected+1);
function mapJump(mode,recovery){
const flags=overview.recorder_map_presence[mode];
return overview.seconds.slice(selected+1).find(r=>allowed(r)&&(recovery?
flags[r.timestamp]&&!overview.recorder_map_presence.standard?.[r.timestamp]:!flags[r.timestamp]));
}
el('mapMode').onchange=()=>select(selected,false);
el('nextMapUnknown').onclick=()=>{
const row=mapJump(el('mapMode').value,false);if(row)select(row.timestamp)};
el('nextRecovery').onclick=()=>{
const row=mapJump('recovered',true);if(row){el('mapMode').value='recovered';select(row.timestamp)}};
el('slider').oninput=e=>select(Number(e.target.value));

el('chart').onclick=e=>select((e.clientX-e.target.getBoundingClientRect().left)/e.target.clientWidth*overview.seconds.length);

el('evidence').onchange=()=>evidence(true);
el('round').onchange=e=>{roundFilter=e.target.value;
draw();

const row=overview.seconds.find(allowed);
if(row)select(row.timestamp)};
el('jump').onchange=e=>{if(e.target.value!=='')select(Number(e.target.value))};

el('video').ontimeupdate=()=>{const v=el('video'),offset=v.seekable.length?v.seekable.start(0):0;

el('playback').textContent='元動画 再生位置 '+Math.max(0,v.currentTime-offset).toFixed(3)+'秒';

const n=Math.floor(v.currentTime-offset);
if(!v.seeking&&n!==selected)select(n,false)};

(async()=>{overview=await api('/api/overview');
el('mapControls').hidden=!overview.recorder_map_presence?.standard;
el('trackedMode').hidden=el('trackedMode').disabled=!overview.recorder_map_presence?.tracked;
el('summary').textContent=overview.seconds.length+
'秒行 / 映像観測 '+overview.observed_seconds+'秒 / 元動画 '+
overview.original_duration_float_seconds+'秒'+
(overview.coverage_scope==='PILOT_ONLY'?'（pilot出力）':'');

el('slider').max=overview.seconds.length-1;
el('time').max=overview.seconds.length-1;

overview.round_candidates.forEach(n=>{const o=document.createElement('option');
o.value=n;
o.textContent='Round '+n+'（候補を含む）';
el('round').append(o)});

el('video').src=base+'/video';
overview.event_candidates.forEach(event=>{const option=document.createElement('option');
option.value=Math.floor(event.upper_timestamp);
option.textContent=event.kind+' ['+event.lower_timestamp.toFixed(2)+', '+
event.upper_timestamp.toFixed(2)+']秒';el('jump').append(option)});
el('json').href=base+'/download.json';
el('csv').href=base+'/download.csv';

el('evaluation').textContent=fmt(await api('/api/evaluation'));
const requested=Number(new URLSearchParams(location.search).get('second')||0);
const initial=Number.isFinite(requested)?
Math.max(0,Math.min(overview.seconds.length-1,requested)):0;
el('video').addEventListener('loadedmetadata',()=>select(initial,true),{once:true});
await select(initial,false);

})().catch(e=>{el('summary').textContent=e.message;
el('summary').className='error'});

</script></html>"""


CSV_NAME = "timeline_1s_PRIVATE.csv"
EVALUATION_NAME = "evaluation_PRIVATE.json"


def byte_range(header: str | None, size: int) -> tuple[int, int, int]:
    if header is None:
        return 0, size - 1, 200
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not match or not any(match.groups()):
        raise ValueError("Single byte range required")
    left, right = match.groups()
    if not left:
        suffix = int(right)
        if suffix <= 0:
            raise ValueError("Positive suffix required")
        return max(0, size - suffix), size - 1, 206
    start = int(left)
    end = min(int(right), size - 1) if right else size - 1
    if not 0 <= start <= end < size:
        raise ValueError("Range outside original recording")
    return start, end, 206


def file_state(stream: BinaryIO) -> tuple[int, int, int]:
    """Identity, size and modification time: a cheap check that a file was not touched."""
    status = os.fstat(stream.fileno())
    return status.st_ino, status.st_size, status.st_mtime_ns


def stream_sha(stream: BinaryIO) -> str:
    result = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        result.update(block)
    return result.hexdigest()


def sealed_json(path: Path, sha256: str) -> dict[str, Any]:
    """Parse exactly the bytes the export sealed."""
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"{path.name} is missing since the export") from exc
    if hashlib.sha256(payload).hexdigest() != sha256:
        raise ValueError(f"{path.name} changed since the export")
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} is not an evaluation handoff")
    return value


def recording_view_metadata(bundle: dict[str, Any]) -> dict[str, Any]:
    """Keep the selected timeline window separate from original recording length."""
    duration = Fraction(bundle["recording"]["duration_seconds"])
    original = Fraction(bundle.get("original_recording_duration_seconds", str(duration)))
    if duration <= 0 or original < duration:
        raise ValueError("Original recording cannot be shorter than the analysed window")
    return {
        "duration_seconds": str(duration),
        "duration_float_seconds": float(duration),
        "original_duration_float_seconds": float(original),
        "coverage_scope": bundle.get("coverage_scope", "UNSPECIFIED"),
    }


def make_server(
    bundle_path: Path, policy_path: Path, *, port: int = 0, map_report_path: Path | None = None,
    standard_map_report_path: Path | None = None, evaluation_path: Path | None = None,
    tracked_map_report_path: Path | None = None,
) -> ThreadingHTTPServer:
    bundle = read_json(bundle_path)
    if bundle.get("version") != VERSION or bundle.get("formal_outputs") != 0:
        raise ValueError("Development application bundle required")
    bound = read_json(bundle_path.parent / "completion_PRIVATE.json")["output_sha256s"]
    if file_sha(bundle_path) != bound[bundle_path.name]:
        raise ValueError("Bundle digest mismatch")
    # The CSV and the evaluation are shown as part of the same result, so they must be
    # the files the export sealed. One the seal does not name is never served.
    csv_path = bundle_path.parent / CSV_NAME
    if CSV_NAME in bound and (not csv_path.is_file() or file_sha(csv_path) != bound[CSV_NAME]):
        raise ValueError("Timeline CSV is missing or changed since the export")
    policy = SourcePolicy(read_json(policy_path))
    source = policy.allowed[bundle["source"]["source_sha256"]]
    video = Path(source["managed_path"])
    with video.open("rb") as recording:
        video_state = file_state(recording)
        if stream_sha(recording) != source["source_sha256"] or (
            file_state(recording) != video_state
        ):
            raise ValueError("Original registered recording changed")
    token = secrets.token_urlsafe(24)
    seconds = bundle["seconds"]
    recorder_map = (
        load_map_timeline(map_report_path, bundle_path, bundle) if map_report_path else None
    )
    map_modes = {"recovered": recorder_map} if recorder_map is not None else {}
    if standard_map_report_path is not None:
        if (map_report_path is None or read_json(map_report_path).get("primary_report_sha256")
                != file_sha(standard_map_report_path)):
            raise ValueError("Standard Map report must be the recovery report's exact input")
        map_modes["standard"] = load_map_timeline(standard_map_report_path, bundle_path, bundle)
    if tracked_map_report_path is not None:
        if recorder_map is None or standard_map_report_path is None:
            raise ValueError("Tracking requires the original development Map pair")
        map_modes["tracked"] = load_map_timeline(tracked_map_report_path, bundle_path, bundle)
    mode_assessments = {}
    for name, result in map_modes.items():
        path = {"standard": standard_map_report_path, "recovered": map_report_path,
                "tracked": tracked_map_report_path}[name]
        if path is None or result is None:
            continue
        report = read_json(path)
        mode_assessments[name] = {
            "generation": file_sha(path), "formal_outputs": 0,
            "evaluation": result["summary"],
            "coverage": report.get("operable_coverage"),
            "recognition_evidence": report.get("multi_marker_replay", {}).get("counts", {}),
            "input_dependencies": report.get("multi_marker_replay", {}).get("input_sha256s", {}),
        }
    evaluation = None
    if evaluation_path is None and EVALUATION_NAME in bound:
        evaluation = sealed_json(bundle_path.parent / EVALUATION_NAME, bound[EVALUATION_NAME])
    if evaluation_path is not None:
        evaluation = read_json(evaluation_path)
        if (recorder_map is None or evaluation.get("formal_outputs") != 0
                or evaluation["formal_promotion"] is not None
                or evaluation["development_map"]["summary"] != recorder_map["summary"]
                or evaluation["source"]["source_id"] != bundle["source"]["source_id"]):
            raise ValueError("Explicit assessment does not match the development Map report")
    map_assets: dict[str, bytes] = {}
    map_atlases: list[dict[str, Any]] = []
    if recorder_map is not None and map_report_path is not None:
        display_path = map_report_path.with_suffix(".display.json")
        if display_path.exists():
            map_atlases, map_assets = load_map_display(
                display_path, map_report_path, recorder_map["rows"],
            )
    overview = {
        **recording_view_metadata(bundle),
        "native_origin_seconds": float(Fraction(bundle["recording"]["native_origin_seconds"])),
        "observed_seconds": sum(r["observation_present"] for r in seconds),
        "round_candidates": sorted({n for r in seconds for n in r["round_number"]["candidates"]}),
        "event_candidates": [
            {k: event[k] for k in ("kind", "lower_timestamp", "upper_timestamp")}
            for event in bundle["events"].values()
        ],
        "seconds": [
            {
                "timestamp": r["timestamp"],
                "round_candidates": r["round_number"]["candidates"],
                **{d: r[d]["value"] for d in ("round_state", "life_state", "camera_state")},
            }
            for r in seconds
        ],
    }
    if recorder_map is not None:
        from valorant_ai_coach.knowledge import load_game_knowledge

        overview["recorder_map"] = recorder_map["summary"]
        overview["recorder_map_names"] = {m.uuid: m.name for m in load_game_knowledge().maps}
        overview["recorder_map_atlases"] = map_atlases
        overview["recorder_map_presence"] = {
            mode: [
                any(p["kind"] == "selected" for p in row["recorder_map_observations"])
                for row in result["rows"]
            ]
            for mode, result in map_modes.items()
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass  # No private URL, timestamps or Source paths in access logs.

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            prefix = "/" + token
            if not parsed.path.startswith(prefix + "/"):
                self.send_error(404)
                return
            route = parsed.path[len(prefix) :]
            query = parse_qs(parsed.query)
            try:
                if route == "/video":
                    # Hashed once at startup; a changed size or time refuses the file
                    # without reading the whole recording again for every range.
                    self.media(video, state=video_state)
                    return
                if route in {"/download.json", "/download.csv"}:
                    path = bundle_path if route.endswith("json") else csv_path
                    if path.name not in bound:
                        self.send_error(404)
                        return
                    self.media(path, sha256=bound[path.name])
                    return
                data: Any
                if route == "/":
                    payload, content_type = HTML.encode("utf-8"), "text/html; charset=utf-8"
                elif route == "/api/recorder-map/atlas":
                    atlas = map_assets.get(query.get("sha", [""])[0])
                    if atlas is None:
                        self.send_error(404)
                        return
                    payload, content_type = atlas, "image/png"
                else:
                    if route == "/api/overview":
                        data = overview
                    elif route == "/api/second":
                        second = int(query["n"][0])
                        if not 0 <= second < len(seconds):
                            raise ValueError("Second outside recording")
                        data = seconds[second]
                    elif route == "/api/evidence":
                        data = bundle["observations"][query["id"][0]]
                    elif route == "/api/event":
                        data = bundle["events"][query["id"][0]]
                    elif route == "/api/map-analysis":
                        data = mode_assessments[query.get("mode", ["recovered"])[0]]
                    elif route == "/api/evaluation":
                        if evaluation is None:
                            self.send_error(404)
                            return
                        data = evaluation
                    elif route == "/api/recorder-map" and recorder_map is not None:
                        second = int(query["n"][0])
                        if not 0 <= second < len(seconds):
                            raise ValueError("Second outside recording")
                        mode = query.get("mode", ["recovered"])[0]
                        data = map_modes[mode]["rows"][max(0, second - 9):second + 1]
                    else:
                        self.send_error(404)
                        return
                    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)
            except (ValueError, KeyError, IndexError):
                self.send_error(400, "Invalid timeline query")
            except (BrokenPipeError, ConnectionResetError):
                pass

        def media(
            self, path: Path, *, sha256: str | None = None,
            state: tuple[int, int, int] | None = None,
        ) -> None:
            try:
                stream = path.open("rb")
            except OSError:
                self.send_error(409, "File is missing since the viewer started")
                return
            with stream:
                # Checked on the open file, so what is checked is what is sent.
                unchanged = (state is None or file_state(stream) == state) and (
                    sha256 is None or stream_sha(stream) == sha256
                )
                if unchanged:
                    self.send_media(path, stream)
            if not unchanged:
                # Answered after closing: Windows cannot replace a file still held open.
                self.send_error(409, "File changed since the viewer started")

        def send_media(self, path: Path, stream: BinaryIO) -> None:
            size = os.fstat(stream.fileno()).st_size
            try:
                start, end, status = byte_range(self.headers.get("Range"), size)
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(status)
            self.send_header(
                "Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            )
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Cache-Control", "no-store")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            stream.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                block = stream.read(min(1024 * 1024, remaining))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.viewer_url = f"http://127.0.0.1:{server.server_port}/{token}/"  # type: ignore[attr-defined]
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--development-map-report", type=Path)
    parser.add_argument("--standard-map-report", type=Path)
    parser.add_argument("--review-packet", type=Path)
    parser.add_argument("--review-answers", type=Path)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    if args.review_packet is not None:
        if (args.review_answers is None or args.bundle is not None or args.policy is not None
                or args.development_map_report is not None or args.standard_map_report is not None):
            parser.error("Review mode requires --review-packet and --review-answers")
        from .timeline_review import make_review_server

        server = make_review_server(args.review_packet, args.review_answers, port=args.port)
    else:
        if args.bundle is None or args.policy is None or args.review_answers is not None:
            parser.error("Timeline mode requires --bundle and --policy")
        server = make_server(
            args.bundle, args.policy, port=args.port, map_report_path=args.development_map_report,
            standard_map_report_path=args.standard_map_report,
        )
    print(server.viewer_url, flush=True)  # type: ignore[attr-defined]
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
