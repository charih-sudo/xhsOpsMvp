"""AI 小红书代运营工作台 - 标准库可运行 MVP。

搜索：Tavily 公共搜索索引（非小红书站内官方 API）；AI：OpenAI 兼容模型。
不抓取登录态、不绕过平台风控、不执行自动发布。
"""
import json
import os
import re
import sqlite3
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).parent
DB = ROOT / 'workspace.sqlite3'
STATIC = ROOT / 'static' / 'index.html'


def load_env():
    path = ROOT / '.env'
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        s = line.strip()
        if not s or s.startswith('#') or '=' not in s:
            continue
        key, val = s.split('=', 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


load_env()

PRESETS = [
    {'name':'消费维权科普号','persona':'专业、清楚、有同理心，谨慎说明法律争议，不承诺退款结果','audience':'遇到培训、婚介、医美、健身退款争议的消费者','goal':'引导有真实服务争议的读者进行合规咨询'},
    {'name':'律师专业号','persona':'严谨、专业、口语化，信息准确，避免绝对化法律结论','audience':'希望了解消费纠纷处理路径的人群','goal':'建立专业信任并获取有效咨询'},
    {'name':'情感咨询观察号','persona':'平实、有故事感、不制造焦虑','audience':'关注情感服务合同与退款争议的人群','goal':'建立内容可信度和有效互动'},
    {'name':'泛生活经验号','persona':'自然、第一人称但不虚构真实经历','audience':'对生活经验有兴趣的小红书用户','goal':'积累收藏和关注'},
]


def db_conn():
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_conn() as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            account_type TEXT NOT NULL,
            topic TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            payload TEXT NOT NULL
        )''')


def call_json(url, data, token=None, timeout=35):
    raw = json.dumps(data, ensure_ascii=False).encode('utf-8')
    headers = {'Content-Type':'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = Request(url, data=raw, headers=headers, method='POST')
    try:
        with urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode('utf-8'))
    except HTTPError as exc:
        detail = exc.read(600).decode('utf-8', 'replace')
        raise ValueError(f'第三方接口返回 HTTP {exc.code}: {detail[:200]}') from exc
    except (URLError, TimeoutError) as exc:
        raise ValueError(f'外部接口连接失败：{exc}') from exc


def text_arg(data, key, limit=300, default=''):
    val = data.get(key, default)
    if not isinstance(val, str):
        return default
    return val.strip()[:limit]


def search_notes(data):
    api_key = os.getenv('TAVILY_API_KEY', '').strip()
    if not api_key:
        raise ValueError('请先在 .env 配置 TAVILY_API_KEY，或使用「手动导入」粘贴参考笔记。')
    account = text_arg(data, 'account_type', 100)
    keywords = text_arg(data, 'keywords', 180)
    if not account:
        raise ValueError('请输入账号类型')
    if not keywords:
        keywords = account
    terms = [t.strip() for t in re.split(r'[，,、\n]+', keywords) if t.strip()][:3]
    all_items, seen, warnings = [], set(), []
    successful_searches = 0
    for word in terms:
        q = f'site:xiaohongshu.com/explore/ {word} {account}'
        payload = {'query':q, 'search_depth':'basic', 'max_results':8,
                   'include_domains':['xiaohongshu.com'],
                   'include_answer':False, 'include_raw_content':False,
                   'include_published_date': True}
        try:
            result = call_json('https://api.tavily.com/search', payload, api_key)
        except ValueError as e:
            warnings.append(str(e))
            continue
        if not isinstance(result, dict) or not isinstance(result.get('results'), list):
            warnings.append('搜索服务返回格式错误')
            continue
        successful_searches += 1
        for r in result['results']:
            if not isinstance(r, dict):
                continue
            url = str(r.get('url','')).split('#')[0]
            try:
                host = urlparse(url).hostname or ''
            except ValueError:
                continue
            if not (host == 'xiaohongshu.com' or host.endswith('.xiaohongshu.com')):
                continue
            if not url.startswith('https://') or url in seen:
                continue
            seen.add(url)
            all_items.append({
                'id': f'n{len(all_items)+1}', 'title':str(r.get('title',''))[:200],
                'url':url, 'excerpt':str(r.get('content',''))[:650],
                'published_at':str(r.get('published_date') or ''),
                'likes':None, 'collects':None, 'comments':None,
                'origin':'搜索引擎索引', 'verified_hot':False,
            })
    if not successful_searches:
        raise ValueError('搜索失败：' + '；'.join(warnings))
    return {'items':all_items[:24], 'warnings':warnings,
            'notice':'搜索结果是网页索引候选，不代表小红书真实热门排序；无法据此确认点赞、收藏或最新排名。'}


def parse_llm_json(content):
    text = content.strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text, flags=re.I)
        text = re.sub(r'\s*```$', '', text)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        a, b = text.find('{'), text.rfind('}')
        if a < 0 or b <= a:
            raise ValueError('模型未返回可解析 JSON，请点击重新生成。')
        obj = json.loads(text[a:b+1])
    if not isinstance(obj, dict):
        raise ValueError('模型返回格式错误')
    for key in ('titles','body','cover_text','hashtags','analysis'):
        if key not in obj:
            raise ValueError(f'模型缺少字段 {key}，请重新生成')
    if not isinstance(obj['titles'], list) or not isinstance(obj['hashtags'], list):
        raise ValueError('模型标题或标签格式错误')
    return obj


def generate_article(data):
    key = os.getenv('LLM_API_KEY','').strip()
    if not key:
        raise ValueError('请先在 .env 配置 LLM_API_KEY。')
    base = os.getenv('LLM_BASE_URL', 'https://api.deepseek.com').rstrip('/')
    if not base.startswith('https://'):
        raise ValueError('LLM_BASE_URL 必须是 HTTPS URL')
    endpoint = base if base.endswith('/chat/completions') else base + '/chat/completions'
    model = os.getenv('LLM_MODEL','deepseek-chat')
    account = text_arg(data, 'account_type', 100)
    if not account:
        raise ValueError('请输入账号类型')
    topic = text_arg(data, 'topic', 180)
    if not topic:
        raise ValueError('请输入目标选题')
    persona = text_arg(data, 'persona', 500, '专业、亲切、自然，避免模板化')
    audience = text_arg(data, 'audience', 300, '该领域感兴趣的用户')
    goal = text_arg(data, 'goal', 200, '收藏、互动、有效咨询')
    style = text_arg(data, 'style', 70, '知识干货')
    length = data.get('length', 650)
    try:
        length = min(1100, max(350, int(length)))
    except (ValueError, TypeError):
        length = 650
    refs = data.get('sources', [])
    if not isinstance(refs, list):
        refs = []
    refs = refs[:8]
    safe_refs = []
    for r in refs:
        if isinstance(r, dict):
            safe_refs.append({'title':str(r.get('title',''))[:160],
                              'excerpt':str(r.get('excerpt',''))[:500],
                              'url':str(r.get('url',''))[:500],
                              'likes':r.get('likes'), 'collects':r.get('collects'),
                              'comments':r.get('comments')})
    system = '''你是专业的小红书内容策划助手。你只参考候选资料分析选题角度与标题规律，严禁逐句改写、拼接或复制参考笔记正文。
不将搜索候选宣称为已核实的高热度笔记。不伪造亲身经历、真实案例、交易、法律条文、裁判结果、数据、身份或用户反馈。
凡是法律、医疗、金融等高风险陈述，谨慎措辞，无法核实的事实不用；引导读者核对合同与证据，避免“包退”“必胜”等承诺。
优先原创、自然、有明确价值的中文小红书图文文案。仅输出合法 JSON 对象，不用 Markdown 代码围栏。
JSON 字段：titles（3条不同角度可选标题的字符串数组），body（完整正文字符串），cover_text（封面上两行以内的短文案字符串），hashtags（5个话题标签字符串数组），analysis（80字以内的选题依据和参考内容局限字符串）。'''
    user = {'账号类型':account, '账号人设':persona, '目标读者':audience, '运营目标':goal,
            '本期选题':topic, '内容形式':style, '正文目标中文字数':length,
            '候选参考资料（非已验证爆款，不代表真实站内热度）':safe_refs,
            '写作要求':'开头用真实而非虚构的冲突/问题切入；正文3-5个紧凑段落；给出实用操作建议；结尾自然互动或合规咨询引导；避免重复案例或重复标题。'}
    result = call_json(endpoint, {'model':model, 'temperature':0.7,
                                  'messages':[{'role':'system','content':system},
                                              {'role':'user','content':json.dumps(user,ensure_ascii=False)}]}, key, 75)
    choices = result.get('choices') or []
    if not choices:
        raise ValueError('模型接口没有返回候选内容')
    raw = choices[0].get('message',{}).get('content') or ''
    article = parse_llm_json(raw)
    article['titles'] = [str(s)[:100] for s in article['titles'][:5]]
    article['hashtags'] = [str(s)[:50] for s in article['hashtags'][:8]]
    article['body'] = str(article['body'])
    article['cover_text'] = str(article['cover_text'])
    article['analysis'] = str(article['analysis'])
    article['sources'] = [{'title':r['title'], 'url':r['url']} for r in safe_refs]
    title = (article['titles'] or [topic])[0]
    with db_conn() as conn:
        cursor = conn.execute('INSERT INTO articles(created_at,account_type,topic,title,body,payload) VALUES(?,?,?,?,?,?)',
                             (datetime.now(timezone.utc).isoformat(),account,topic,title,article['body'],json.dumps(article,ensure_ascii=False)))
        article['id'] = cursor.lastrowid
    return article


def articles_history():
    with db_conn() as conn:
        return [dict(row) for row in conn.execute('SELECT id,created_at,account_type,topic,title FROM articles ORDER BY id DESC LIMIT 50')]


class Handler(BaseHTTPRequestHandler):
    def send(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ('/','/index.html'):
            body = STATIC.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == '/api/config':
            self.send(200, {'presets':PRESETS,'search_ready':bool(os.getenv('TAVILY_API_KEY')),
                            'ai_ready':bool(os.getenv('LLM_API_KEY'))})
        elif self.path == '/api/history':
            self.send(200, {'items':articles_history()})
        elif self.path.startswith('/api/article/'):
            try:
                item_id = int(self.path.rsplit('/',1)[-1])
                with db_conn() as conn:
                    row = conn.execute('SELECT payload FROM articles WHERE id=?',(item_id,)).fetchone()
                if row:
                    self.send(200, {'article':json.loads(row['payload'])})
                else:
                    self.send(404, {'error':'记录不存在'})
            except ValueError:
                self.send(400, {'error':'无效文章ID'})
        else:
            self.send(404, {'error':'资源不存在'})

    def do_POST(self):
        try:
            if self.path not in ('/api/search','/api/generate'):
                return self.send(404, {'error':'接口不存在'})
            length = int(self.headers.get('Content-Length', '0'))
            if length <= 0:
                raise ValueError('请求体不能为空')
            if length > 120000:
                return self.send(413, {'error':'请求过大'})
            data = json.loads(self.rfile.read(length).decode('utf-8'))
            if not isinstance(data, dict):
                raise ValueError('参数必须是 JSON 对象')
            output = search_notes(data) if self.path == '/api/search' else generate_article(data)
            self.send(200,output)
        except (ValueError, UnicodeDecodeError) as e:
            self.send(400,{'error':str(e)})
        except Exception:
            traceback.print_exc()
            self.send(500,{'error':'服务端处理异常，请查看终端日志'})

    def log_message(self, fmt, *args):
        print('[访问]',fmt % args)


if __name__ == '__main__':
    init_db()
    host = os.getenv('HOST','127.0.0.1')
    port = int(os.getenv('PORT','8765'))
    print(f'小红书代运营工作台已启动：http://{host}:{port}')
    print('提醒：仅限本地使用。上线前需要加入身份认证、访问限制与数据保护。')
    ThreadingHTTPServer((host,port),Handler).serve_forever()
