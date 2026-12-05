"""Durable private support inbox, shared by the existing bot and SSH panel bridge."""
import os,json,re,base64
from datetime import datetime,timezone,timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
import requests
import mysql.connector
from dotenv import load_dotenv

def db():
 load_dotenv(Path(__file__).resolve().parent/'.env')
 c=mysql.connector.connect(host=os.getenv('MYSQL_HOST','localhost'),port=int(os.getenv('MYSQL_PORT','3306')),user=os.environ['MYSQL_USER'],password=os.getenv('MYSQL_PASSWORD',''),database=os.getenv('MYSQL_DATABASE','botexness'),charset='utf8mb4',connection_timeout=10)
 cursor=c.cursor();cursor.execute("SET time_zone='+00:00'");cursor.close();return c

def init_schema():
 c=db()
 try:
  cur=c.cursor()
  cur.execute("""CREATE TABLE IF NOT EXISTS support_threads (
   telegram_id BIGINT PRIMARY KEY, username VARCHAR(255), first_name VARCHAR(255), last_name VARCHAR(255),
   status VARCHAR(12) NOT NULL DEFAULT 'open', topic VARCHAR(24) NOT NULL DEFAULT 'unclassified', blocked BOOLEAN NOT NULL DEFAULT FALSE,
   last_read_id BIGINT NOT NULL DEFAULT 0, handled_through_id BIGINT NOT NULL DEFAULT 0, updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
  ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
  cur.execute("""CREATE TABLE IF NOT EXISTS support_messages (
   id BIGINT PRIMARY KEY AUTO_INCREMENT, telegram_id BIGINT NOT NULL,
   direction VARCHAR(10) NOT NULL, kind VARCHAR(20) NOT NULL DEFAULT 'text', text TEXT,
   file_id TEXT, telegram_message_id BIGINT NULL, reply_to_id BIGINT NULL, request_id VARCHAR(80) NULL,
   delivery VARCHAR(16) NOT NULL, error VARCHAR(255) NULL,
   created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
   UNIQUE KEY support_update (telegram_id,telegram_message_id,direction),
   UNIQUE KEY support_request (request_id), KEY support_thread_page (telegram_id,id)
  ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
  cur.execute("SHOW COLUMNS FROM support_threads LIKE 'handled_through_id'")
  if not cur.fetchone():cur.execute('ALTER TABLE support_threads ADD COLUMN handled_through_id BIGINT NOT NULL DEFAULT 0')
  cur.execute("SHOW COLUMNS FROM support_messages LIKE 'reply_to_id'")
  if not cur.fetchone():cur.execute('ALTER TABLE support_messages ADD COLUMN reply_to_id BIGINT NULL')
  cur.execute("SHOW COLUMNS FROM support_threads LIKE 'topic'")
  if not cur.fetchone():cur.execute("ALTER TABLE support_threads ADD COLUMN topic VARCHAR(24) NOT NULL DEFAULT 'unclassified'")
  cur.execute("""CREATE TABLE IF NOT EXISTS support_events (
   id BIGINT PRIMARY KEY AUTO_INCREMENT,telegram_id BIGINT NOT NULL,kind VARCHAR(20) NOT NULL,
   topic VARCHAR(24) NULL,event_key VARCHAR(80) NULL UNIQUE,created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
   KEY support_event_period (created_at,kind),KEY support_event_thread (telegram_id,id)
  ) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
  cur.execute("CREATE TABLE IF NOT EXISTS support_meta (name VARCHAR(80) PRIMARY KEY,value VARCHAR(100) NOT NULL) DEFAULT CHARSET=utf8mb4")
  cur.execute("INSERT IGNORE INTO support_meta (name,value) VALUES ('events_since',%s)",(datetime.now(timezone.utc).isoformat(),))
  c.commit()
 finally:c.close()

def topics():return {'cadastro':'Cadastro','canal':'Acesso ao canal','conta':'Dúvida sobre a conta','outro':'Outro assunto','unclassified':'Não informado'}

def add_event(cur,tid,kind,topic=None,key=None):
 cur.execute('INSERT IGNORE INTO support_events (telegram_id,kind,topic,event_key) VALUES (%s,%s,%s,%s)',(tid,kind,topic,key))

def assign_topic(payload):
 tid=user_id(payload.get('telegram_id'));topic=payload.get('topic');key=payload.get('event_key')
 if topic not in topics():raise ValueError('Assunto inválido.')
 if key is not None and (not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9:_-]{1,80}',key)):raise ValueError('Identificador da triagem inválido.')
 c=db()
 try:
  cur=c.cursor(dictionary=True);cur.execute('SELECT telegram_id,topic FROM support_threads WHERE telegram_id=%s FOR UPDATE',(tid,));thread=cur.fetchone()
  if not thread:raise ValueError('Conversa não encontrada. Use /suporte no bot para iniciar.')
  if key:
   cur.execute('SELECT id FROM support_events WHERE event_key=%s',(key,))
   if cur.fetchone():return {'ok':True,'topic':thread['topic'],'duplicate':True}
  if topic!=thread['topic'] or key:
   cur.execute('UPDATE support_threads SET topic=%s WHERE telegram_id=%s',(topic,tid));add_event(cur,tid,'topic',topic,key);c.commit()
  return {'ok':True,'topic':topic}
 finally:c.close()

# Full recorded history, independent from read receipts and the 50-message page.
# Manual waiting/closure resolves only messages present at that explicit action.
def thread_projection():
 return """t.*, (SELECT MIN(w.created_at) FROM support_messages w
 WHERE w.telegram_id=t.telegram_id AND w.direction='in'
 AND w.id>GREATEST(t.handled_through_id,COALESCE((SELECT MAX(o.id) FROM support_messages o WHERE o.telegram_id=t.telegram_id AND o.direction='out' AND o.delivery='sent'),0))) AS waiting_since"""

def user_id(value):
 text=str(value)
 if not re.fullmatch(r'[1-9][0-9]{0,17}',text):raise ValueError('Conversa inválida.')
 return int(text)

def serialized(row):
 result=dict(row)
 for key in ['telegram_id']:
  if key in result:result[key]=str(result[key])
 for key,value in result.items():
  if isinstance(value,datetime):result[key]=value.replace(tzinfo=timezone.utc).isoformat()
 if 'direction' in result:result['can_reply']=bool(result.get('telegram_message_id') and result.get('delivery') in ['sent','received'])
 result.pop('file_id',None)
 return result

def incoming(user,message_id,kind,text='',file_id=None):
 tid=user_id(user['id']);c=db()
 try:
  cur=c.cursor()
  cur.execute("INSERT INTO support_threads (telegram_id,username,first_name,last_name) VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE username=VALUES(username),first_name=VALUES(first_name),last_name=VALUES(last_name)",(tid,user.get('username'),user.get('first_name'),user.get('last_name')))
  cur.execute('SELECT status FROM support_threads WHERE telegram_id=%s FOR UPDATE',(tid,));previous=cur.fetchone()[0]
  cur.execute("INSERT IGNORE INTO support_messages (telegram_id,direction,kind,text,file_id,telegram_message_id,delivery) VALUES (%s,'in',%s,%s,%s,%s,'received')",(tid,kind,str(text or '')[:10000],file_id,message_id))
  if cur.rowcount:
   cur.execute("UPDATE support_threads SET status='open',blocked=FALSE,updated_at=UTC_TIMESTAMP(6) WHERE telegram_id=%s",(tid,))
   if previous=='closed':add_event(cur,tid,'reopened')
  c.commit()
 finally:c.close()

def outgoing_command(tid,content):
 tid=user_id(tid);c=db()
 try:
  cur=c.cursor();cur.execute('INSERT IGNORE INTO support_threads (telegram_id) VALUES (%s)',(tid,))
  kind='photo' if content.get('tipo')=='foto' else 'text';text=content.get('caption','') if kind=='photo' else content.get('texto','')
  cur.execute("INSERT INTO support_messages (telegram_id,direction,kind,text,file_id,delivery) VALUES (%s,'out',%s,%s,%s,'sent')",(tid,kind,text,content.get('file_id')))
  cur.execute("UPDATE support_threads SET updated_at=UTC_TIMESTAMP(6) WHERE telegram_id=%s",(tid,));c.commit()
 finally:c.close()

def list_threads(payload):
 query=str(payload.get('query',''))[:120];mode=payload.get('filter','open');offset=max(0,min(int(payload.get('offset',0)),100000));order=payload.get('order','priority');topic=payload.get('topic','')
 if topic and topic not in topics():raise ValueError('Assunto inválido.')
 today=datetime.now(ZoneInfo('America/Sao_Paulo')).date().isoformat();followups={}
 for tid,day in (payload.get('followups') or {}).items():
  try:
   user_id(tid);datetime.strptime(day,'%Y-%m-%d');followups[str(tid)]=day
  except (ValueError,TypeError):continue
 due={tid:day for tid,day in followups.items() if day<today}
 c=db()
 try:
  cur=c.cursor(dictionary=True);where=['1=1'];args=[]
  if mode in ['open','waiting','closed']:where.append('t.status=%s');args.append(mode)
  if mode=='due':
   if due:where.append('t.telegram_id IN ('+','.join(['%s']*len(due))+')');args.extend(due)
   else:where.append('1=0')
  if topic:where.append('t.topic=%s');args.append(topic)
  if query:where.append("CONCAT_WS(' ',t.username,t.first_name,t.last_name,t.telegram_id) LIKE %s");args.append('%'+query+'%')
  if mode=='unread':where.append("EXISTS (SELECT 1 FROM support_messages u WHERE u.telegram_id=t.telegram_id AND u.direction='in' AND u.id>t.last_read_id)")
  clause=' AND '.join(where);cur.execute('SELECT COUNT(*) AS total FROM support_threads t WHERE '+clause,args);total=cur.fetchone()['total']
  projected='NULL AS followup';projected_args=[]
  if followups:
   projected='CASE t.telegram_id '+''.join('WHEN %s THEN %s ' for _ in followups)+'END AS followup'
   for tid,day in followups.items():projected_args.extend([tid,day])
  ordering='t.updated_at DESC,t.telegram_id DESC'
  sort_args=[]
  if order=='priority':
   ordering="""t.blocked ASC,CASE WHEN t.status='open' AND waiting_since IS NOT NULL THEN 0 WHEN followup<%s THEN 1 ELSE 2 END ASC,
   CASE WHEN t.status='open' THEN waiting_since END ASC,CASE WHEN followup<%s THEN followup END ASC,t.updated_at DESC,t.telegram_id DESC""";sort_args=[today,today]
  cur.execute('SELECT '+thread_projection()+', '+projected+", (SELECT COUNT(*) FROM support_messages u WHERE u.telegram_id=t.telegram_id AND u.direction='in' AND u.id>t.last_read_id) AS unread, (SELECT LEFT(COALESCE(m.text,''),180) FROM support_messages m WHERE m.telegram_id=t.telegram_id ORDER BY m.id DESC LIMIT 1) AS preview FROM support_threads t WHERE "+clause+' ORDER BY '+ordering+' LIMIT 30 OFFSET %s',projected_args+args+sort_args+[offset]);rows=[serialized(r) for r in cur.fetchall()]
  cur.execute("SELECT COUNT(*) AS total FROM support_messages m JOIN support_threads t ON t.telegram_id=m.telegram_id WHERE m.direction='in' AND m.id>t.last_read_id")
  return {'threads':rows,'total':total,'unread':cur.fetchone()['total'],'today':today}
 finally:c.close()

def messages(payload):
 tid=user_id(payload.get('telegram_id'));before=max(0,int(payload.get('before',0)));c=db()
 try:
  cur=c.cursor(dictionary=True);cur.execute('SELECT '+thread_projection()+' FROM support_threads t WHERE t.telegram_id=%s',(tid,));thread=cur.fetchone()
  if not thread:raise ValueError('Conversa não encontrada.')
  args=[tid];sql=message_select()+' WHERE m.telegram_id=%s'
  if before:sql+=' AND m.id<%s';args.append(before)
  cur.execute(sql+' ORDER BY m.id DESC LIMIT 51',args);rows=cur.fetchall();more=len(rows)>50;rows=rows[:50]
  return {'thread':serialized(thread),'messages':[serialized(r) for r in reversed(rows)],'has_more':more}
 finally:c.close()

def message_select():
 return """SELECT m.id,m.telegram_id,m.direction,m.kind,m.text,m.delivery,m.error,m.request_id,m.created_at,m.telegram_message_id,m.reply_to_id,
 r.text AS reply_text,r.kind AS reply_kind,r.direction AS reply_direction
 FROM support_messages m LEFT JOIN support_messages r ON r.id=m.reply_to_id AND r.telegram_id=m.telegram_id"""

def search_messages(payload):
 tid=user_id(payload.get('telegram_id'));query=str(payload.get('query','')).strip();before=max(0,int(payload.get('before',0)))
 if not query or len(query)>120:raise ValueError('Busque por um texto de até 120 caracteres.')
 c=db()
 try:
  cur=c.cursor(dictionary=True);cur.execute('SELECT telegram_id FROM support_threads WHERE telegram_id=%s',(tid,))
  if not cur.fetchone():raise ValueError('Conversa não encontrada.')
  sql=message_select()+" WHERE m.telegram_id=%s AND LOCATE(%s,COALESCE(m.text,''))>0";args=[tid,query]
  if before:sql+=' AND m.id<%s';args.append(before)
  cur.execute(sql+' ORDER BY m.id DESC LIMIT 21',args);rows=cur.fetchall()
  return {'messages':[serialized(r) for r in rows[:20]],'has_more':len(rows)>20,'query':query}
 finally:c.close()

def mark_read(payload):
 tid=user_id(payload.get('telegram_id'));last=max(0,int(payload.get('last_id',0)));c=db()
 try:
  cur=c.cursor();cur.execute('SELECT COALESCE(MAX(id),0) FROM support_messages WHERE telegram_id=%s',(tid,));last=min(last,cur.fetchone()[0]);cur.execute('UPDATE support_threads SET last_read_id=GREATEST(last_read_id,%s) WHERE telegram_id=%s',(last,tid));c.commit();return {'ok':True}
 finally:c.close()

def set_status(payload):
 tid=user_id(payload.get('telegram_id'));status=payload.get('status')
 if status not in ['open','waiting','closed']:raise ValueError('Situação inválida.')
 c=db()
 try:
  cur=c.cursor();cur.execute('SELECT status FROM support_threads WHERE telegram_id=%s FOR UPDATE',(tid,));previous=cur.fetchone()
  if not previous:raise ValueError('Conversa não encontrada.')
  previous=previous[0]
  if status in ['waiting','closed']:
   cur.execute('SELECT COALESCE(MAX(id),0) FROM support_messages WHERE telegram_id=%s',(tid,));last=cur.fetchone()[0]
   cur.execute('UPDATE support_threads SET handled_through_id=GREATEST(handled_through_id,%s) WHERE telegram_id=%s',(last,tid))
  cur.execute('UPDATE support_threads SET status=%s WHERE telegram_id=%s',(status,tid))
  if status=='closed' and previous!='closed':add_event(cur,tid,'closed')
  elif previous=='closed' and status!='closed':add_event(cur,tid,'reopened')
  c.commit();return {'ok':True}
 finally:c.close()

def send_text(payload):
 tid=user_id(payload.get('telegram_id'));text=payload.get('text');key=payload.get('request_id');reply_id=payload.get('reply_to_id') or 0
 if not re.fullmatch(r'[0-9]{1,18}',str(reply_id)):raise ValueError('Mensagem de referência inválida.')
 reply_id=int(reply_id)
 if not isinstance(text,str) or not text.strip() or len(text)>4096:raise ValueError('Escreva uma mensagem de até 4.096 caracteres.')
 if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,80}',key):raise ValueError('Identificador do envio inválido.')
 c=db()
 try:
  cur=c.cursor(dictionary=True);cur.execute('SELECT * FROM support_messages WHERE request_id=%s',(key,));old=cur.fetchone()
  if old:
   if old['telegram_id']!=tid or old['text']!=text or int(old.get('reply_to_id') or 0)!=reply_id:raise ValueError('O identificador já foi usado para outra mensagem.')
   return {'message':serialized(old),'duplicate':True}
  cur.execute('SELECT * FROM support_threads WHERE telegram_id=%s FOR UPDATE',(tid,));thread=cur.fetchone()
  if not thread:raise ValueError('Conversa não encontrada. Aguarde uma mensagem da pessoa no bot.')
  if thread['blocked']:raise ValueError('O Telegram informou bloqueio do bot para esta conversa.')
  reply_telegram_id=None
  if reply_id:
   cur.execute('SELECT telegram_message_id,delivery FROM support_messages WHERE id=%s AND telegram_id=%s',(reply_id,tid));original=cur.fetchone()
   if not original or not original['telegram_message_id'] or original['delivery'] not in ['sent','received']:raise ValueError('Esta mensagem não possui referência válida para responder no Telegram.')
   reply_telegram_id=int(original['telegram_message_id'])
  try:
   cur.execute("INSERT INTO support_messages (telegram_id,direction,kind,text,request_id,reply_to_id,delivery) VALUES (%s,'out','text',%s,%s,%s,'sending')",(tid,text,key,reply_id or None));mid=cur.lastrowid;c.commit()
  except mysql.connector.IntegrityError:
   c.rollback();cur.execute('SELECT * FROM support_messages WHERE request_id=%s',(key,));old=cur.fetchone()
   if not old or old['telegram_id']!=tid or old['text']!=text or int(old.get('reply_to_id') or 0)!=reply_id:raise ValueError('Envio duplicado incompatível.')
   return {'message':serialized(old),'duplicate':True}
  delivery='uncertain';error='O envio ficou sem confirmação. Confira no Telegram antes de tentar novamente.';telegram_id=None;blocked=False
  try:
   telegram_payload={'chat_id':tid,'text':text}
   if reply_telegram_id:telegram_payload['reply_parameters']={'message_id':reply_telegram_id,'allow_sending_without_reply':False}
   response=requests.post('https://api.telegram.org/bot'+os.environ['TOKEN']+'/sendMessage',json=telegram_payload,timeout=(8,20),allow_redirects=False)
   data=response.json()
   if response.status_code==200 and data.get('ok'):
    accepted_id=int(data['result']['message_id'])
    if str(data['result']['chat']['id'])!=str(tid):raise ValueError('Conversa divergente na confirmação.')
    telegram_id=accepted_id;delivery='sent';error=None
   elif response.status_code in [400,401,403,404,429] or data.get('ok') is False:
    delivery='failed';error='O Telegram recusou o envio. Verifique acesso, bloqueio ou limite de mensagens.';blocked=response.status_code==403
  except Exception:pass
  cur.execute('UPDATE support_messages SET delivery=%s,error=%s,telegram_message_id=%s WHERE id=%s',(delivery,error,telegram_id,mid))
  cur.execute("UPDATE support_threads SET updated_at=UTC_TIMESTAMP(6),blocked=%s WHERE telegram_id=%s",(blocked,tid));c.commit()
  cur.execute('SELECT * FROM support_messages WHERE id=%s',(mid,));return {'message':serialized(cur.fetchone())}
 finally:c.close()

def media(payload):
 mid=int(payload.get('message_id',0));c=db()
 try:
  cur=c.cursor(dictionary=True);cur.execute("SELECT kind,file_id FROM support_messages WHERE id=%s AND kind='photo'",(mid,));row=cur.fetchone()
  if not row or not row['file_id']:raise ValueError('Imagem não disponível.')
 finally:c.close()
 token=os.environ['TOKEN'];r=requests.post('https://api.telegram.org/bot'+token+'/getFile',json={'file_id':row['file_id']},timeout=15,allow_redirects=False);result=r.json()
 if not result.get('ok'):raise ValueError('A imagem não está disponível no Telegram.')
 path=result['result'].get('file_path','')
 if not re.fullmatch(r'[A-Za-z0-9_./-]+',path) or path.startswith('/') or '..' in path:raise ValueError('Caminho de imagem inválido.')
 r=requests.get('https://api.telegram.org/file/bot'+token+'/'+path,timeout=20,allow_redirects=False,stream=True);r.raise_for_status();data=bytearray()
 for chunk in r.iter_content(65536):
  data.extend(chunk)
  if len(data)>8*1024*1024:raise ValueError('A imagem excede o limite de 8 MB do painel.')
 mime='image/jpeg' if data.startswith(b'\xff\xd8\xff') else 'image/png' if data.startswith(b'\x89PNG\r\n\x1a\n') else None
 if not mime:raise ValueError('Formato de imagem não suportado.')
 return {'mime':mime,'data':base64.b64encode(data).decode()}

def metrics(payload):
 now=datetime.now(timezone.utc);zone=ZoneInfo('America/Sao_Paulo');local=now.astimezone(zone)
 start=(local-timedelta(days=29)).replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc);start_sql=start.replace(tzinfo=None);end_sql=now.replace(tzinfo=None)
 c=db()
 try:
  cur=c.cursor(dictionary=True)
  cur.execute("""SELECT i.telegram_id,i.started_at,MIN(o.created_at) AS responded_at FROM
   (SELECT telegram_id,MIN(id) AS first_id,MIN(created_at) AS started_at FROM support_messages WHERE direction='in' GROUP BY telegram_id) i
   LEFT JOIN support_messages o ON o.telegram_id=i.telegram_id AND o.direction='out' AND o.delivery='sent' AND o.id>i.first_id
   WHERE i.started_at>=%s AND i.started_at<=%s GROUP BY i.telegram_id,i.started_at""",(start_sql,end_sql))
  samples=[];unanswered=0;cohort=cur.fetchall()
  def dt(v):return v if isinstance(v,datetime) else datetime.fromisoformat(v)
  for row in cohort:
   if row['responded_at'] is None:unanswered+=1
   else:samples.append(max(0,(dt(row['responded_at'])-dt(row['started_at'])).total_seconds()))
  samples.sort();n=len(samples);median=(samples[n//2] if n%2 else (samples[n//2-1]+samples[n//2])/2) if n else None
  cur.execute("SELECT kind,COUNT(*) AS total FROM support_events WHERE created_at>=%s AND created_at<=%s AND kind IN ('closed','reopened') GROUP BY kind",(start_sql,end_sql));events={r['kind']:r['total'] for r in cur.fetchall()}
  cur.execute('SELECT topic,COUNT(*) AS total FROM support_threads GROUP BY topic');distribution=[{'topic':r['topic'],'label':topics().get(r['topic'],'Não informado'),'total':r['total']} for r in cur.fetchall()]
  cur.execute("SELECT value FROM support_meta WHERE name='events_since'");tracking=cur.fetchone()
  cur.execute('SELECT MIN(created_at) AS first_message FROM support_messages');history=cur.fetchone()['first_message']
  return {'from':start.isoformat(),'to':now.isoformat(),'timezone':'America/Sao_Paulo','first_response_median_seconds':median,'responded_conversations':n,'new_conversations':len(cohort),'unanswered_new_conversations':unanswered,'closed':events.get('closed',0),'reopened':events.get('reopened',0),'events_since':tracking['value'] if tracking else None,'history_since':serialized({'at':history})['at'] if history else None,'topics':sorted(distribution,key=lambda r:(-r['total'],r['label']))}
 finally:c.close()

def execute(action,payload):
 # Never start Telegram polling here: the deployed bot remains the sole receiver.
 return {'threads':list_threads,'messages':messages,'search':search_messages,'topic':assign_topic,'metrics':metrics,'read':mark_read,'status':set_status,'send':send_text,'media':media}[action](payload)
