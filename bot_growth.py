"""Pure helpers for source tracking and unambiguous canonical client IDs."""
import re
from uuid import UUID

def source_from_args(args):
 if len(args or [])!=1:return None
 value=args[0]
 return value[4:] if isinstance(value,str) and re.fullmatch(r'src_[A-Za-z0-9_-]{1,60}',value) else None

def full_uid(value):
 try:return str(UUID(str(value))) if len(str(value))==36 else None
 except (ValueError,AttributeError):return None

def resolve_uid(verified_uid,rows,occupied=()):
 raw=str(verified_uid or '').lower();canonical=full_uid(raw)
 if not canonical and not re.fullmatch(r'[0-9a-f]{8}',raw):return None
 candidates={full_uid(row.get('client_uid')) for row in rows if str(row.get('client_uid','')).lower()==raw or (not canonical and str(row.get('client_uid','')).lower().startswith(raw+'-'))}
 candidates.discard(None)
 if len(candidates)!=1:return None
 result=next(iter(candidates))
 if any(str(uid or '').lower() in [raw,result] or result.startswith(str(uid or '').lower()+'-') for uid in occupied if uid):return None
 return result
