#!/usr/bin/env python3
"""Local, read-only OpenAPI lookup. Python standard library only."""
import argparse
import json
import os
import re
import sys
import time
import uuid
import tempfile
from datetime import datetime, timezone

DEFAULT_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'swagger.json')
METHODS = {'get', 'post', 'put', 'patch', 'delete', 'head', 'options', 'trace'}


def pointer(doc, ref):
    if not ref.startswith('#/'):
        raise ValueError('Only local JSON pointers beginning #/ are supported')
    value = doc
    for raw in ref[2:].split('/'):
        if re.search(r'~(?![01])', raw):
            raise ValueError('Invalid JSON pointer escape')
        key = raw.replace('~1', '/').replace('~0', '~')
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def validate_cap(max_chars):
    if type(max_chars) is not int or not 500 <= max_chars <= 30000:
        raise ValueError('max_chars must be an integer from 500 to 30000')


def bounded(value, max_chars=8000):
    validate_cap(max_chars)
    encoded = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if len(encoded) <= max_chars:
        return encoded
    result = {'truncated': True, 'original_chars': len(encoded),
              'notice': 'Select one section, response_code, or schema_ref; reduce depth.', 'preview': ''}
    # Account for escaping in the envelope, retaining valid JSON within the cap.
    lo, hi = 0, max_chars
    while lo < hi:
        mid = (lo + hi + 1) // 2
        result['preview'] = encoded[:mid]
        if len(json.dumps(result, ensure_ascii=False, separators=(',', ':'))) <= max_chars:
            lo = mid
        else:
            hi = mid - 1
    result['preview'] = encoded[:lo]
    return json.dumps(result, ensure_ascii=False, separators=(',', ':'))


class Swagger:
    def __init__(self, source, feedback_dir=None):
        self.feedback_dir = os.path.abspath(feedback_dir or os.getenv("OZON_SWAGGER_FEEDBACK_DIR", os.path.join(os.path.dirname(__file__), ".ozon-swagger", "feedback")))
        self.source = os.path.abspath(source)
        self.signature = None

    def feedback(self, category, summary, details='', query=None, operation_id=None, method=None, path=None):
        if category not in {'missing_operation','search','schema','feature'}:
            raise ValueError('Invalid feedback category')
        fields = dict(summary=summary, details=details, query=query, operation_id=operation_id, method=method, path=path)
        for key, value in fields.items():
            cap = 200 if key == 'summary' else 4000 if key == 'details' else 500
            if value is not None and (not isinstance(value,str) or len(value)>cap):
                raise ValueError('Invalid or oversized feedback field: '+key)
        if not summary.strip():
            raise ValueError('summary must not be empty')
        note = {'receipt_id':str(uuid.uuid4()), 'timestamp':datetime.now(timezone.utc).isoformat(), 'interface_revision':'1.1', 'category':category, **{k:v for k,v in fields.items() if v is not None}}
        os.makedirs(self.feedback_dir, mode=0o700, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.pending-',dir=self.feedback_dir)
        try:
            with os.fdopen(fd,'w',encoding='utf-8') as stream:
                json.dump(note,stream,ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary,os.path.join(self.feedback_dir,note['receipt_id']+'.json'))
        finally:
            os.unlink(temporary)
        return {'receipt_id':note['receipt_id'],'timestamp':note['timestamp'],'saved':True}

    def feedback_list(self, limit=8):
        if not 1 <= limit <= 30:
            raise ValueError('limit must be 1..30')
        from pathlib import Path
        paths = sorted(Path(self.feedback_dir).glob('*.json'),key=lambda p:p.stat().st_mtime_ns,reverse=True)
        notes = []
        for path in paths[:limit]:
            with path.open(encoding='utf-8') as stream:
                notes.append(json.load(stream))
        return {'total':len(paths),'notes':notes}

    def refresh(self):
        stat = os.stat(self.source)
        signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        if signature == self.signature:
            return
        with open(self.source, encoding='utf-8') as stream:
            doc = json.load(stream)
        operations = []
        for path, item in doc['paths'].items():
            for method, operation in item.items():
                if method in METHODS:
                    operations.append((method.upper(), path, operation, item))
        self.doc, self.operations, self.signature = doc, operations, signature

    def status(self):
        self.refresh()
        return {'source': self.source, 'bytes': self.signature[1],
                'version': self.doc.get('openapi', self.doc.get('swagger')),
                'operations': len(self.operations), 'paths': len(self.doc['paths']),
                'interface_version': '1.1', 'read_only': True}

    def search(self, query='', method=None, tag=None, limit=8):
        self.refresh()
        if type(limit) is not int or not 1 <= limit <= 30:
            raise ValueError('limit must be an integer from 1 to 30')
        tokens = query.casefold().split()
        hits = []
        for verb, path, op, _ in self.operations:
            if method and verb != method.upper():
                continue
            if tag and not any(tag.casefold() in t.casefold() for t in op.get('tags', [])):
                continue
            primary = ' '.join([path, op.get('operationId', '')]).casefold()
            haystack = ' '.join([primary, op.get('summary') or '', op.get('description') or '', *op.get('tags', [])]).casefold()
            if not all(token in haystack for token in tokens):
                continue
            summary = (op.get('summary') or '').casefold()
            summary_hits = sum(t in summary for t in tokens)
            # Prefer summary coverage and adjacent query words over incidental prose.
            adjacent = sum((a + ' ' + b) in summary for a, b in zip(tokens, tokens[1:]))
            compactness = 20 * summary_hits / max(len(summary.split()), 1)
            score = 12 * summary_hits + 8 * adjacent + compactness + sum(5 if t in primary else 1 for t in tokens)
            exact = query.casefold() in (path.casefold(), op.get('operationId', '').casefold())
            hits.append(((-int(exact), -score), path, verb, {'operation_id': op.get('operationId'), 'method': verb, 'path': path, 'summary': (op.get('summary') or '')[:200]}))
        hits.sort(key=lambda h: h[:3])
        return {'total': len(hits), 'results': [h[3] for h in hits[:limit]],
                'notice': 'Literal case-insensitive AND search; no automatic translation. Use swagger_show with operation_id or method+path.'}

    def expand(self, value, depth, seen=()):
        if isinstance(value, dict):
            if '$ref' in value:
                ref = value['$ref']
                if ref in seen:
                    return {'$ref': ref, 'notice': 'cycle'}
                if depth == 0:
                    return value
                try:
                    target = pointer(self.doc, ref)
                except (KeyError, IndexError, ValueError, TypeError):
                    return {'$ref': ref, 'notice': 'unresolved or external reference'}
                return {'$ref': ref, 'resolved': self.expand(target, depth - 1, seen + (ref,)),
                        **({'siblings': self.expand({k:v for k,v in value.items() if k != '$ref'}, depth, seen)} if len(value)>1 else {})}
            return {k: self.expand(v, depth, seen) for k, v in value.items()}
        if isinstance(value, list):
            return [self.expand(v, depth, seen) for v in value]
        return value

    def show(self, operation_id=None, method=None, path=None, sections=None, schema_ref=None, depth=0, response_code=None):
        if schema_ref and any(v is not None for v in (operation_id, method, path, response_code)):
            raise ValueError('schema_ref cannot be combined with operation selectors or response_code')
        if operation_id is not None and (method is not None or path is not None):
            raise ValueError('Use operation_id or method+path, not both')
        self.refresh()
        if type(depth) is not int or not 0 <= depth <= 3:
            raise ValueError('depth must be an integer from 0 to 3')
        if schema_ref:
            if not schema_ref.startswith(('#/components/schemas/', '#/definitions/')):
                raise ValueError('schema_ref must select a named schema or its child, never the document root')
            return {'schema_ref': schema_ref, 'schema': self.expand(pointer(self.doc, schema_ref), depth)}
        matches = [r for r in self.operations if (r[2].get('operationId') == operation_id if operation_id else method and path and r[0] == method.upper() and r[1] == path)]
        if len(matches) != 1:
            raise ValueError('Select exactly one operation by operation_id or method+path; found %d' % len(matches))
        verb, path, op, item = matches[0]
        sections = sections or ['summary']
        if isinstance(sections, str):
            sections = sections.split(',')
        if not sections or any(s not in {'summary','parameters','request','responses'} for s in sections):
            raise ValueError('sections: summary, parameters, request, responses')
        result = {'operation_id': op.get('operationId'), 'method': verb, 'path': path}
        if 'summary' in sections:
            result.update({k: op[k] for k in ('summary','description','tags','deprecated','security') if k in op})
            result['drill_down'] = {'sections': ['parameters','request','responses'], 'response_codes': list(op.get('responses', {})), 'schema_ref': '#/components/schemas/<name>[/properties/<field>]', 'depth': '0..3'}
        if 'parameters' in sections:
            merged = {(p.get('in'),p.get('name'),p.get('$ref')):p for p in item.get('parameters',[])}
            merged.update({(p.get('in'),p.get('name'),p.get('$ref')):p for p in op.get('parameters',[])})
            result['parameters'] = list(merged.values())
        if 'request' in sections:
            result['request'] = op.get('requestBody', {})
        if 'responses' in sections:
            responses = op.get('responses', {})
            if response_code is not None:
                if str(response_code) not in responses:
                    raise ValueError('Unknown response_code')
                responses = {str(response_code): responses[str(response_code)]}
            result['responses'] = responses
        return self.expand(result, depth)


PROPERTIES = {
 'category': {'type':'string','enum':['missing_operation','search','schema','feature']}, 'summary': {'type':'string','maxLength':200}, 'details': {'type':'string','maxLength':4000}, 'query': {'type':'string'}, 'method': {'type':'string'}, 'tag': {'type':'string'},
 'limit': {'type':'integer','minimum':1,'maximum':30}, 'operation_id': {'type':'string'},
 'path': {'type':'string'}, 'sections': {'type':'array','items':{'type':'string','enum':['summary','parameters','request','responses']}},
 'schema_ref': {'type':'string'}, 'depth': {'type':'integer','minimum':0,'maximum':3},
 'response_code': {'type':'string'}, 'max_chars': {'type':'integer','minimum':500,'maximum':30000}}
TOOL_KEYS = {'swagger_search':['query','method','tag','limit'], 'swagger_show':['operation_id','method','path','sections','schema_ref','depth','response_code'], 'swagger_status':[], 'swagger_feedback':['category','summary','details','query','operation_id','method','path']}

def call(core, name, args):
    if name not in TOOL_KEYS:
        raise ValueError('Unknown tool')
    if not isinstance(args, dict) or set(args) - set(TOOL_KEYS[name] + ['max_chars']):
        raise ValueError('Unknown arguments or invalid arguments object')
    args = dict(args)
    cap = args.pop('max_chars', 8000)
    validate_cap(cap)
    return bounded(getattr(core, name.removeprefix('swagger_'))(**args), cap)


def serve(core):
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get('jsonrpc') != '2.0' or not isinstance(request.get('method'),str):
                raise ValueError('Invalid JSON-RPC request')
            if 'id' not in request:
                continue
            method = request['method']
            if method == 'initialize':
                version = request.get('params',{}).get('protocolVersion','2024-11-05')
                result = {'protocolVersion':version if version in {'2024-11-05','2025-03-26','2025-06-18','2025-11-25'} else '2024-11-05', 'capabilities':{'tools':{}}, 'serverInfo':{'name':'ozon-swagger-local','version':'1.1.0'}}
            elif method == 'ping':
                result = {}
            elif method == 'tools/list':
                result = {'tools':[{'name':name,'description':desc,'inputSchema':{'type':'object','properties':{k:PROPERTIES[k] for k in keys+['max_chars']},'additionalProperties':False, **({'required':['category','summary']} if name == 'swagger_feedback' else {})}, 'annotations':{'readOnlyHint':name != 'swagger_feedback','openWorldHint':False}} for (name,keys),desc in zip(TOOL_KEYS.items(),['Search local Ozon Swagger. Short literal Russian/English matches.','Read selected operation sections or one local named schema.','Read local source metadata and current interface version.','Save a local feedback note. Never include secrets. No automatic implementation.'])]}
            elif method == 'tools/call':
                try:
                    params = request.get('params',{})
                    result = {'content':[{'type':'text','text':call(core,params.get('name'),params.get('arguments',{}))}]}
                except Exception as error:
                    result = {'isError':True,'content':[{'type':'text','text':str(error)[:500]}]}
            else:
                print(json.dumps({'jsonrpc':'2.0','id':request['id'],'error':{'code':-32601,'message':'Method not found'}}),flush=True)
                continue
            response = {'jsonrpc':'2.0','id':request['id'],'result':result}
        except Exception as error:
            response = {'jsonrpc':'2.0','id':request.get('id') if isinstance(request,dict) else None,'error':{'code':-32700 if isinstance(error,json.JSONDecodeError) else -32600,'message':str(error)[:200]}}
        print(json.dumps(response,ensure_ascii=False),flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',default=os.getenv('OZON_SWAGGER_PATH',DEFAULT_SOURCE))
    parser.add_argument('--feedback-dir')
    parser.add_argument('command', choices=['search','show','status','serve','feedback','feedback-list'])
    for key in ['category','summary','details']:
        parser.add_argument('--'+key)
    parser.add_argument('--query',default='')
    for key in ['method','tag','operation-id','path','schema-ref','response-code']:
        parser.add_argument('--'+key)
    parser.add_argument('--sections',default='summary')
    parser.add_argument('--depth',type=int,default=0)
    parser.add_argument('--limit',type=int,default=8)
    parser.add_argument('--max-chars',type=int,default=8000)
    args = parser.parse_args()
    core = Swagger(args.source,args.feedback_dir)
    if args.command == 'serve':
        serve(core)
        return
    try:
        validate_cap(args.max_chars)
        if args.command == 'feedback':
            result = core.feedback(args.category,args.summary,args.details or '',args.query,args.operation_id,args.method,args.path)
        elif args.command == 'feedback-list':
            result = core.feedback_list(args.limit)
        elif args.command == 'search':
            result = core.search(args.query,args.method,args.tag,args.limit)
        elif args.command == 'show':
            result = core.show(args.operation_id,args.method,args.path,args.sections,args.schema_ref,args.depth,args.response_code)
        else:
            result = core.status()
        print(bounded(result,args.max_chars))
    except Exception as error:
        print(str(error),file=sys.stderr)
        sys.exit(1)

if __name__ == '__main__':
    main()
