"""猫苑图鉴 Supabase持久化版：沿用原网页与低内存匹配模块。"""
import base64
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
import json
import math
import os
from pathlib import Path
import threading
from time import perf_counter
from urllib.parse import quote
import uuid
from flask import Flask, Response, abort, jsonify, redirect, request, send_from_directory, session
from cloud_store import Store, CloudError, cat_view

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY') or os.urandom(32)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
store = Store()
create_lock = threading.Lock()
match_jobs_lock = threading.Lock()
match_jobs = {}
match_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="maoyuan-match")
warmup_lock = threading.Lock()
warmup_state = 'idle'
warmup_retry_at = 0.0
FIELDS = {'名字':40,'活动区域':120,'毛色':100,'体型':100,'性格':500,'常见行为':2000,'发现地点':200,'备注':2000,'性别':20,'绝育情况':30}


@app.after_request
def allow_main_site_editor(response):
    origin = request.headers.get('Origin')
    path = request.path
    public_editor = (
        path in {'/healthz', '/api/public/cats', '/api/public/map_areas'}
        or path.startswith('/api/public/cats/')
    )
    if public_editor:
        response.vary.add('Origin')
        if origin == 'https://maoyuanjinlu.netlify.app':
            response.headers['Access-Control-Allow-Origin'] = origin
            if request.method == 'OPTIONS':
                response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, OPTIONS'
                response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    return response


@app.errorhandler(CloudError)
def cloud_error(error):
    status = 409 if error.status == 409 else 503
    app.logger.error('CLOUD_STORAGE_ERROR status=%s', error.status)
    return jsonify(message='资料已被其他访客修改，请重新载入' if status == 409 else '云端存储暂不可用，请检查Supabase配置或服务状态。没有切换到临时文件保存。'), status


@app.errorhandler(413)
def too_large(error):
    return jsonify(message='提交内容过大，请选择10 MB以内照片'), 413


def cats():
    return [cat_view(r) for r in store.rows('maoyuan_cats')]


def maps():
    rows = store.rows('maoyuan_map_areas')
    return {r['name']:r['data'] for r in rows}, {r['name']:str(r['revision']) for r in rows}


def parse_image(value):
    try:
        head, encoded = value.split(',',1)
        mime = head.split(';')[0].removeprefix('data:')
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, AttributeError): abort(400, '照片格式无效')
    ext = {'image/jpeg':'.jpg','image/png':'.png','image/webp':'.webp'}.get(mime)
    valid = (mime == 'image/jpeg' and raw.startswith(b'\xff\xd8\xff')) or (mime == 'image/png' and raw.startswith(b'\x89PNG\r\n\x1a\n')) or (mime == 'image/webp' and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP')
    if not ext or not valid or not raw or len(raw)>10*1024*1024: abort(400, '照片格式或大小不符合要求')
    return raw,mime,ext


@app.route('/')
@app.route('/index.html')
def index(): return send_from_directory('.', 'index.html')


@app.route('/contribute')
def contribute(): return send_from_directory('.', 'public_editor.html')


@app.route('/api/cats')
@app.route('/api/public/cats')
@app.route('/cats_detail.json')
def get_cats():
    response=jsonify(cats());response.headers['Cache-Control']='no-store';return response


@app.route('/api/map_areas')
@app.route('/map_areas.json')
def get_map():
    response=jsonify(maps()[0]);response.headers['Cache-Control']='no-store';return response


@app.route('/api/public/map_areas')
def get_public_map():
    areas,versions=maps();response=jsonify(areas=areas,versions=versions);response.headers['Cache-Control']='no-store';return response


@app.route('/api/public/map_areas',methods=['PUT'])
def put_map():
    if not store.rows('maoyuan_cats'):
        return jsonify(message='云端尚未完成迁移，请管理员先完成迁移，不要重新录入旧档案'),503
    p=request.get_json(silent=True)
    if not isinstance(p,dict):return jsonify(message='无效资料'),400
    name,pos=p.get('area'),p.get('position')
    if not isinstance(name,str) or not 1<=len(name.strip())<=120 or not isinstance(pos,dict):return jsonify(message='请填写活动区域'),400
    place=pos.get('地图标准地点')
    if not isinstance(place,str) or not 1<=len(place.strip())<=200:return jsonify(message='请填写标准地点'),400
    for axis in ('x','y'):
        v=pos.get(axis)
        if isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or not 0<=v<=100:return jsonify(message='坐标应为0—100'),400
    position={'x':round(pos['x'],2),'y':round(pos['y'],2),'地图标准地点':place.strip()}
    row=store.write('maoyuan_map_areas',name.strip(),position,p.get('_version'))
    return jsonify(status='success',area=name.strip(),position=row['data'],version=str(row['revision']))


@app.route('/api/public/cats',methods=['POST'])
@app.route('/api/public/cats/<int:cat_id>',methods=['PUT'])
def save_cat(cat_id=None):
    if cat_id is None:
        # Serialize retries on the single Gunicorn worker.
        with create_lock:
            return persist_cat(None)
    return persist_cat(cat_id)


def persist_cat(cat_id):
    if cat_id is None and not store.rows('maoyuan_cats'):
        return jsonify(message='云端尚未完成迁移，请管理员先完成迁移，不要重新录入旧档案'),503
    p=request.get_json(silent=True)
    if not isinstance(p,dict):return jsonify(message='无效资料'),400
    submission = None
    if cat_id is None:
        try: submission = str(uuid.UUID(str(p.get('submission_id',''))))
        except ValueError:return jsonify(message='请刷新编辑页后重新提交'),400
        existing=store.rows('maoyuan_cats',{'data->>_submission_id':'eq.'+submission})
        if existing:
            saved = existing[0]
            queued = saved['data'].get('匹配状态') == '待匹配' and schedule_match(saved) is not None
            return jsonify(status='success', cat=cat_view(saved), match_queued=queued), 200
    previous=store.cat(cat_id) if cat_id is not None else None
    if cat_id is not None and previous is None:return jsonify(message='找不到猫咪'),404
    if previous and str(p.get('_version'))!=str(previous['revision']):raise CloudError(409)
    data=dict(previous['data']) if previous else {}
    for field,limit in FIELDS.items():
        value=p.get(field,data.get(field,''))
        if not isinstance(value,str) or len(value.strip())>limit:return jsonify(message=field+'格式无效或过长'),400
        data[field]=value.strip()
    if not data['名字'] or not data['活动区域']:return jsonify(message='请填写名字和活动区域'),400
    if p.get('photo_data'):
        raw,mime,ext=parse_image(p['photo_data']);name='public-'+uuid.uuid4().hex+ext
        store.upload(name,raw,mime);data['照片']=name
    elif not previous:return jsonify(message='新增猫咪请提供照片'),400
    data.pop('id',None);data.pop('_version',None)
    if submission:data['_submission_id']=submission
    data.setdefault('猫苑评价', []);data['匹配状态']='待匹配'
    row=store.write('maoyuan_cats',cat_id,data,previous['revision'] if previous else None)
    print('CLOUD_CAT_SAVED id=%s revision=%s' % (row['id'],row['revision']),flush=True)
    queued = schedule_match(row) is not None
    return jsonify(status='success', cat=cat_view(row), match_queued=queued), 200 if previous else 201


def prepare_matcher():
    """Warm the encoder in parallel with the form. Never submit or change a cat."""
    global warmup_state
    with warmup_lock:
        if warmup_state in {'loading', 'ready'} or perf_counter() < warmup_retry_at:
            return warmup_state
        warmup_state = 'loading'
        threading.Thread(target=warm_matcher, name='maoyuan-warmup', daemon=True).start()
        return warmup_state


def warm_matcher():
    global warmup_state, warmup_retry_at
    start = perf_counter()
    try:
        from cat_match_v2 import encode_features
        # Prime the actual inference path, including tokenizer and CPU workspaces.
        encode_features(["校园猫咪性格温顺"])
        with warmup_lock:
            warmup_state = 'ready'
        print(f'CLOUD_MATCH_WARMUP seconds={perf_counter()-start:.3f}', flush=True)
    except Exception:
        with warmup_lock:
            warmup_state = 'failed'
            warmup_retry_at = perf_counter() + 30
        app.logger.exception('CLOUD_MATCH_WARMUP_FAILED')


def schedule_match(row):
    key = (row['id'], row['revision'])
    with match_jobs_lock:
        if key in match_jobs:
            return match_jobs[key]
        if len(match_jobs) >= 16:
            return None
        job = match_executor.submit(run_match, row)
        match_jobs[key] = job

    def forget(_future):
        with match_jobs_lock:
            if match_jobs.get(key) is job:
                match_jobs.pop(key, None)

    job.add_done_callback(forget)
    return job


def run_match(row):
    cat_id, revision = row['id'], row['revision']
    begin = perf_counter()
    try:
        # Keep the original ranking and usage balancing, with one catalog read.
        catalog = store.rows('maoyuan_cats')
        latest = next((item for item in catalog if item['id'] == cat_id), None)
        if not latest or latest['revision'] != revision:
            raise CloudError(409)
        imported = perf_counter()
        from cat_match_v2 import match_catyuan, initialize_model
        initialize_model()
        ready = perf_counter()
        results = match_catyuan(cat_view(latest), existing_cats=[cat_view(item) for item in catalog if item['id'] != cat_id])
        matched = perf_counter()
        data = dict(latest['data'], 猫苑评价=results, 匹配状态='完成')
        updated = store.write('maoyuan_cats', cat_id, data, revision)
        print(f'CLOUD_MATCH_TIMING id={cat_id} read={imported-begin:.3f}s model={ready-imported:.3f}s '
              f'match={matched-ready:.3f}s write={perf_counter()-matched:.3f}s', flush=True)
        return updated
    except CloudError as error:
        if error.status == 409:
            raise
        app.logger.exception('CLOUD_MATCH_STORAGE_FAILED id=%s', cat_id)
    except Exception:
        app.logger.exception('CLOUD_MATCH_FAILED id=%s', cat_id)

    try:
        store.write('maoyuan_cats', cat_id, dict(row['data'], 匹配状态='匹配失败'), revision)
    except CloudError:
        pass
    return None


@app.get('/api/public/cats/<int:cat_id>')
def get_public_cat(cat_id):
    row = store.cat(cat_id)
    if not row:
        return jsonify(message='找不到猫咪'), 404
    response = jsonify(cat=cat_view(row))
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/public/cats/<int:cat_id>/match',methods=['POST'])
def match_cat(cat_id):
    row = store.cat(cat_id)
    if not row:
        return jsonify(message='找不到猫咪'),404
    p = request.get_json(silent=True) or {}
    if str(p.get('_version')) != str(row['revision']):
        # A newly queued match may have finished while an older editor was submitting the separate match request.
        if row['data'].get('匹配状态') == '完成' and str(int(row['revision']) - 1) == str(p.get('_version')):
            return jsonify(status='success', cat=cat_view(row))
        raise CloudError(409)
    job = schedule_match(row)
    if job is None:
        return jsonify(message='匹配队列暂满，档案已保存，请稍后重试匹配'),429
    if request.args.get('background') == '1':
        return jsonify(status='queued', cat=cat_view(row)),202
    updated = job.result()
    if updated is None:
        return jsonify(message='档案已保存，匹配未完成，可稍后单独重试'),500
    return jsonify(status='success', cat=cat_view(updated))


@app.route('/images/<path:name>')
def image(name):
    if '/' in name or '\\' in name or name.startswith('.'):abort(404)
    try:
        raw,mime=store.image(name)
    except CloudError:
        if name == 'campus-map.jpg':
            return send_from_directory('images',name,max_age=300)
        raise
    return Response(raw,content_type=mime,headers={'Cache-Control':'public,max-age=3600','X-Content-Type-Options':'nosniff'})


@lru_cache(maxsize=64)
def thumbnail(name):
    from PIL import Image, ImageOps

    raw, mime = store.image(name)
    try:
        with Image.open(BytesIO(raw)) as photo:
            # Limit decoding memory on the small Render worker.
            if photo.width * photo.height > 12_000_000:
                return None
            photo.draft("RGB", (480, 480))
            oriented = ImageOps.exif_transpose(photo)
            oriented.thumbnail((480, 480), Image.Resampling.LANCZOS)
            output = BytesIO()
            oriented.save(output, format="WEBP", quality=78, method=2)
            if output.tell() < len(raw):
                return output.getvalue(), "image/webp"
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return None


@app.route('/thumbnails/<path:name>')
def image_thumbnail(name):
    if '/' in name or chr(92) in name or name.startswith('.'):
        abort(404)
    result = thumbnail(name)
    if result is None:
        return redirect('/images/' + quote(name, safe=''))
    raw, mime = result
    return Response(raw, content_type=mime, headers={
        'Cache-Control': 'public, max-age=3600',
        'X-Content-Type-Options': 'nosniff',
    })


@app.get('/healthz')
def health():
    state = prepare_matcher() if request.args.get('prepare') == 'match' else warmup_state
    response = jsonify(service='gallery', release='match-background-v2', matcher=state,
                       vectors=Path(__file__).with_name('maoyuan_vectors.npz').is_file())
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/storage_status')
def storage_status():
    return jsonify(storage='supabase',cats=len(cats()),areas=len(maps()[0]))


@app.route('/admin_login',methods=['GET','POST'])
def admin_login():
    if request.method=='GET':return send_from_directory('.','admin_login.html')
    password=os.environ.get('ADMIN_PASSWORD')
    if password and request.form.get('username')==os.environ.get('ADMIN_USERNAME','admin') and request.form.get('password')==password:
        session['admin_logged_in']=True;return redirect('/admin')
    return '登录失败，请检查账号和密码',401


@app.route('/admin')
def admin():
    if not session.get('admin_logged_in'):return redirect('/admin_login')
    return send_from_directory('.','admin.html')


@app.route('/admin_logout')
def logout():session.clear();return redirect('/')


@app.route('/api/delete_cat/<int:cat_id>',methods=['DELETE'])
def delete_cat(cat_id):
    if not session.get('admin_logged_in'):return jsonify(message='请先登录管理员'),401
    store.request('DELETE','/rest/v1/maoyuan_cats?id=eq.'+str(cat_id));return jsonify(status='success')


# Do not let old administrative writes silently update ephemeral JSON files.
@app.route('/api/add_cat',methods=['POST'])
@app.route('/api/update_cat/<int:cat_id>',methods=['PUT'])
@app.route('/api/map_areas',methods=['POST'])
@app.route('/api/upload',methods=['POST'])
@app.route('/api/rematch_all',methods=['POST'])
def legacy_write(cat_id=None):
    return jsonify(message='云端版请使用相猫台新增/编辑/地图及逐只匹配，旧版批量写入接口已停用，避免误写临时文件'),410


@app.route('/admin/migration', methods=['GET','POST'])
def admin_migration():
    if not session.get('admin_logged_in'):return redirect('/admin_login')
    from migration import prepare,migrate
    if request.method=='POST':
        if request.form.get('confirm')!='IMPORT':return jsonify(message='请在确认框输入IMPORT'),400
        try:return jsonify(status='success',result=migrate(store,Path(__file__).parent))
        except ValueError as e:return jsonify(message=str(e)),400
    try:
        seed,areas,photos=prepare(Path(__file__).parent)
        summary={'cloud_cats':len(store.rows('maoyuan_cats')),'cloud_areas':len(store.rows('maoyuan_map_areas')),
                 'planned_cats':[{'id':c['id'],'名字':c['名字']} for c in seed], 'planned_areas':len(areas),'photos':len(photos)}
    except ValueError as e:return jsonify(message=str(e)),400
    from markupsafe import escape
    return '<meta charset="utf-8"><h2>迁移预检</h2><pre>'+str(escape(json.dumps(summary,ensure_ascii=False,indent=2)))+'</pre><p>只允许向空表导入，不覆盖云端已有档案。确认名单和照片完整后输入IMPORT。</p><form method="post"><input name="confirm" required><button>导入云端</button></form>'


@app.errorhandler(400)
def bad_input(error):
    return jsonify(message='提交资料格式无效，请检查字段与图片'),400


@app.route('/<path:path>')
def static_files(path):
    allowed={'style.css','script.js','detail.js','admin.js','detail.html','favicon.svg'}
    if path not in allowed:abort(404)
    return send_from_directory('.',path)


if __name__=='__main__':app.run(host='0.0.0.0',port=int(os.environ.get('PORT','5000')))
