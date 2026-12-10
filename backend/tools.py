import asyncio, base64, json, os, re, subprocess
from pathlib import Path
from .config import CONFIG, DATA, workspace_path as _wp, full_access, external_tools_enabled, isolated_commands, find_runtime, runtime_missing_message, runtime_path_dirs
def workspace_path(path='.',write=False): return _wp(path,roam=True,write=write)
# Import names that differ from their package names: the most common reason a script fails right after "installing" it.
PACKAGES={'docx':'python-docx','python_docx':'python-docx','pptx':'python-pptx','cv2':'opencv-python','PIL':'Pillow','yaml':'pyyaml',
          'sklearn':'scikit-learn','bs4':'beautifulsoup4','fitz':'PyMuPDF','dotenv':'python-dotenv','win32api':'pywin32','win32com':'pywin32'}
def with_hints(result):
    """Turn common failures into a next step the model can act on."""
    if not isinstance(result,dict): return result
    import re
    missing=re.search(r"No module named '([\w.]+)'",str(result.get('stderr','')))
    if missing:
        name=missing.group(1).split('.')[0]
        if name=='python_docx': result['guidance']="The module is called docx: use 'from docx import Document'. It is already installed."
        else: result['guidance']=(f"Install it with run_command: pip install {PACKAGES.get(name,name)} (pip installs into the same Python that run_code uses), "
                                  "then run the code again.")
    return result
def python_shims():
    """In commands, python and pip mean the Python that run_code uses, so installed packages are found."""
    exe=find_runtime('python')
    if not exe: return ''
    q=exe.replace("'","''")
    return (f"function python {{ & '{q}' @args }}; function py {{ & '{q}' @args }}; "
            f"function pip {{ & '{q}' -m pip @args }}; function pip3 {{ & '{q}' -m pip @args }}; ")
def luminaria_api_env():
    # Lets programs the assistant writes use the user's installed models through the local model manager.
    if CONFIG.get('endpoint','').rstrip('/')!='http://127.0.0.1:8098/v1': return {}
    return {'LUMINARIA_API_BASE':CONFIG['endpoint'],'LUMINARIA_API_KEY':CONFIG.get('model_api_key',''),'LUMINARIA_MODEL':CONFIG.get('model','')}

def schema(name,description,properties,required=(),tier='auto',group='workspace'):
    return {'name':name,'description':description,'parameters':{'type':'object','properties':properties,'required':list(required),'additionalProperties':False},'tier':tier,'group':group}
S={'type':'string'}; I={'type':'integer'}
PATH_NOTE='path: full path anywhere on this PC, or relative to the default folder.'
WORK_CHECK={'type':'object','description':'How Luminaria proves the work succeeded. command: a command that only succeeds when the work is right (tests, running the program). file_exists / file_contains: a result file.','properties':{'type':{'type':'string','enum':['command','file_exists','file_contains']},'command':S,'python':{'type':'boolean'},'inputs':{'type':'array','items':S,'maxItems':128},'expect':{'type':'string','description':'Text the command output must contain.'},'path':S,'text':S},'required':['type'],'additionalProperties':False}
DIRECT_CHECK={**WORK_CHECK,'properties':{**{k:v for k,v in WORK_CHECK['properties'].items() if k not in ('inputs','python')},
              'cwd':{'type':'string','description':'Folder the command runs in (the project folder). Default: the default folder.'}}}
def direct_checks(schema):
    """The same schema with every work check in its direct-command form."""
    if schema==WORK_CHECK: return DIRECT_CHECK
    if isinstance(schema,dict): return {k:direct_checks(v) for k,v in schema.items()}
    if isinstance(schema,list): return [direct_checks(v) for v in schema]
    return schema
BUILTINS=[
 schema('set_work_check','Declare the evidence needed for a direct work request before changing anything. Use an existing test command where possible, or a file content check for a requested artifact. This tool records the check; it does not run commands.',{'check':WORK_CHECK},['check']),
 schema('list_skills','List installed reusable workflow skills.',{},[],'auto','skills'),
 schema('find_capability','Search the built-in catalog of thousands of skills (workflows) and connectors (tools for other apps) when nothing installed fits. Returns IDs for install_capability.',{'query':S,'kind':{'type':'string','enum':['any','skills','connectors']}},['query'],'auto','skills'),
 schema('install_capability','Install a skill or connector from find_capability by its ID so you can use it in this task. Skills are downloaded at a pinned commit; connectors run third-party code. Requires user approval.',{'id':S},['id'],'always','skills'),
 schema('load_skill','Read a named workflow skill before using it.',{'name':S},['name'],'auto','skills'),
 schema('finish_skill','Finish a loaded skill by checking its output files exist. Optionally list the action IDs of sources you used.',{'name':S,'outputs':{'type':'array','items':S,'minItems':1,'maxItems':10},'evidence_actions':{'type':'array','items':S,'maxItems':30}},['name','outputs'],'auto','skills'),
 schema('create_file_workflow','Only when the user explicitly asks for a reviewable plan of changes to many existing files: saves a plan for review in Tools → File workflows and does not execute it. Never use this to create documents; make those with run_code. Declare the user objective, allowed workspace locations, completion criteria, and read/create/edit/trash steps. No shell, permanent deletion, or application control.',{'objective':S,'completion_criteria':S,'allowed_locations':{'type':'array','items':S,'minItems':1,'maxItems':10},'steps':{'type':'array','minItems':1,'maxItems':50,'items':{'type':'object','properties':{'action':{'type':'string','enum':['read','create','edit','trash']},'path':S,'content':S,'old_text':S,'new_text':S},'required':['action','path'],'additionalProperties':False}}},['objective','completion_criteria','allowed_locations','steps'],'approve','planning'),
 schema('list_files','List a folder. '+PATH_NOTE,{'path':S}),
 schema('read_file','Read a UTF-8 text file. For code, read the part you need: start_line and end_line (from search_files results), or offset and limit in characters. '+PATH_NOTE,{'path':S,'start_line':I,'end_line':I,'offset':I,'limit':I},['path']),
 schema('write_file','Create or replace a UTF-8 text file. For a long file, write it in parts: the first part normally, then each next part with append=true. '+PATH_NOTE+' Requires user approval.',{'path':S,'content':S,'append':{'type':'boolean','description':'Add content to the end of the file instead of replacing it.'}},['path','content'],'approve'),
 schema('edit_file','Replace old_text in a file with new_text. old_text must be copied exactly from the file; if it appears more than once, give occurrence (1 = first). On a mismatch the error shows the closest lines. '+PATH_NOTE,{'path':S,'old_text':S,'new_text':S,'occurrence':{'type':'integer','minimum':1,'description':'Which match to replace when old_text appears more than once.'}},['path','old_text','new_text'],'approve'),
 schema('delete_file','Delete one file (never folders). '+PATH_NOTE+' Always asks.',{'path':S},['path'],'always'),
 schema('search_files','Search text files for a literal string, in the default folder or in path (a folder anywhere on this PC).',{'query':S,'path':S},['query']),
 schema('run_command','Run PowerShell. On Windows it runs offline in a temporary workspace. List required workspace files in inputs and use relative paths. Changes to these copies are discarded. Use file tools for lasting edits. timeout is in seconds, up to 600.',{'command':S,'timeout':I,'python':{'type':'boolean','description':'Make bundled Python available offline.'},'inputs':{'type':'array','items':S,'maxItems':128},'cwd':{'type':'string','description':'Folder to run in, for direct commands. Default: the default folder.'}},['command'],'always','execution'),
 schema('screenshot_page','Take a screenshot of a web page or UI you built, to check how it looks: a file on this PC (HTML) or a localhost address (a dev server you started). If the current model can see images, the screenshot is shown to you next; look for layout problems, overlapping or cut-off text, missing styles and errors, then fix them. Not for other websites.',{'address':S,'width':I,'height':I},['address'],'auto','workspace'),
 schema('admin_task','Do one job that needs administrator rights, from a fixed list. Never run administrator commands any other way. operation: install_program or uninstall_program (package = exact winget id, e.g. Git.Git; find it with run_command "winget search <name>"), enable_windows_feature (feature), service_start, service_stop or service_startup (service; startup = automatic|manual|disabled), firewall_allow_port (port 1024-65535, protocol TCP|UDP, name; private networks only), firewall_remove_rule (name). Windows shows an administrator prompt the user must accept.',{'operation':{'type':'string','enum':['install_program','uninstall_program','enable_windows_feature','service_start','service_stop','service_startup','firewall_allow_port','firewall_remove_rule']},'package':S,'feature':S,'service':S,'startup':S,'port':I,'protocol':S,'name':S},['operation'],'always','execution'),
 schema('run_code','Execute Python or JavaScript. On Windows it runs offline in a temporary workspace. List required workspace files in inputs and use relative paths. Changes to these copies are discarded. Use file tools for lasting edits.',{'language':{'type':'string','enum':['python','javascript']},'code':S,'timeout':I,'inputs':{'type':'array','items':S,'maxItems':128},'cwd':{'type':'string','description':'Folder to run in, for direct commands. Default: the default folder.'}},['language','code'],'always','execution'),
 schema('research','Research a question on the web: searches several phrasings, reads the best pages from different sites and returns the relevant passages with their sources. Use it first for plans, comparisons, current facts and anything unfamiliar. Network requests require approval.',{'question':S,'extra_queries':{'type':'array','items':S,'maxItems':2}},['question'],'approve','research'),
 schema('web_search','Search the public web. Returns status, titles, snippets and source URLs. An empty result means no matches for these words, not that the information does not exist.',{'query':S},['query'],'auto','research'),
 schema('web_fetch','Fetch a public web page or PDF as text. Network request requires approval. browser_fallback allows opening it in the connected browser when it needs JavaScript or sign-in; it never logs in or bypasses blocks.',{'url':S,'refresh':{'type':'boolean'},'browser_fallback':{'type':'boolean'}},['url'],'approve','research'),
 schema('discover_tools','Load more tools. more: delete files, schedules, the working brief, conversation history, file workflows. browser or windows: those connectors. all: every connected app.',{'category':{'type':'string','enum':['more','browser','windows','all']}},['category'],'auto','system'),
 schema('inspect_file','Check that a file you made is real and valid: Word, Excel, PowerPoint, PDF, HTML, JSON, CSV, Markdown, code or image. Returns its type, size, a short preview and any problem found.',{'path':S},['path']),
 schema('memory_search','Search the user\'s memory (MEMORY.md) and earlier conversations by literal text.',{'query':S},['query'],'auto','memory'),
 schema('history_read','Retrieve bounded verbatim saved message or tool-output JSON by ID, offset and limit in characters. Small results include parsed original data; large results return excerpts with stable references. Original history remains on disk.',{'message_id':I,'action_id':S,'offset':I,'limit':I},[],'auto','memory'),
 schema('remember','Add a lasting fact or preference to the user\'s memory (MEMORY.md, under Notes). title is a short label. Requires approval.',{'title':S,'content':S},['title','content'],'approve','memory'),
 schema('update_plan','Save or revise the plan for a multi-step task; the user sees it in its own card. Send the full plan each time and use depends_on only for real dependencies. Luminaria, not you, records when a step is finished: while a plan is being carried out you can only add steps.',{'goal':{'type':'string','description':'One sentence: what the finished work achieves.'},'protected_paths':{'type':'array','items':S,'maxItems':24,'description':'User-specified files or folders the plan must leave untouched.'},'steps':{'type':'array','minItems':1,'maxItems':24,'items':{'type':'object','properties':{'id':S,'title':S,'detail':{'type':'string','description':'What will be done and how it will be checked.'},'status':{'type':'string','enum':['pending','active','done','blocked','skipped']},'depends_on':{'type':'array','items':S},'parallel_draft':{'type':'boolean','description':'Only when the user requested parallel work: this independent checked step can be drafted from its description alone on a paired PC.'},'check':WORK_CHECK},'required':['id','title','status'],'additionalProperties':False}}},['steps'],'auto','planning'),
 schema('update_brief','Propose changes to the pinned working brief for this chat when the user states a goal, constraint, decision, pending item or reference to keep. The user sees and can edit it. You cannot add permissions or change entries the user wrote. Never copy passwords, keys or tokens; record where they are kept instead.',{'changes':{'type':'array','minItems':1,'maxItems':8,'items':{'type':'object','properties':{'op':{'type':'string','enum':['add','replace','remove']},'id':{'type':'string','description':'Entry id for replace or remove.'},'section':{'type':'string','enum':['goals','constraints','decisions','pending','references']},'text':{'type':'string','description':'One short sentence, under 300 characters.'}},'required':['op'],'additionalProperties':False}}},['changes'],'auto','planning'),
 schema('create_schedule','Schedule a recurring prompt while Studio is running. Every side effect still needs its normal approval. Minimum interval 5 minutes.',{'title':S,'prompt':S,'interval_minutes':I},['title','prompt','interval_minutes'],'approve','automation'),
]

# Shown only after discover_tools(more), or unlocked by the step that needs them, so small local models see a short,
# clear menu. They can still be called at any time; approvals apply as usual.
# history_read stays offered: shortened outputs and checkpoints point the model to it by name.
EXTRA_TOOLS=frozenset({'delete_file','create_schedule','create_file_workflow','finish_skill','install_capability'})

RETRIEVAL={'research':'web','web_search':'web search','web_fetch':'web','memory_search':'memory','search_files':'workspace files','read_file':'workspace file','history_read':'history'}

def edit_position(text,old,occurrence=None):
    """Where edit_file's old_text sits in text. Errors say how to fix the call: match count, or the closest lines."""
    starts=[]; i=text.find(old)
    while i>=0: starts.append(i); i=text.find(old,i+1)
    line=lambda at:text.count('\n',0,at)+1
    if len(starts)==1 and not occurrence: return starts[0]
    if starts and occurrence:
        if occurrence>len(starts): raise ValueError(f'old_text appears {len(starts)} times; occurrence {occurrence} does not exist.')
        return starts[occurrence-1]
    if starts:
        raise ValueError(f"old_text appears {len(starts)} times (lines {', '.join(str(line(s)) for s in starts[:10])}). Add surrounding lines to make it unique, or give occurrence (1 = first).")
    import difflib
    rows=text.splitlines(); want=old.strip('\n').splitlines() or ['']; size=len(want); best=(0.0,0)
    probe='\n'.join(w.strip() for w in want)
    for n in range(max(1,len(rows)-size+1)):
        score=difflib.SequenceMatcher(None,probe,'\n'.join(r.strip() for r in rows[n:n+size]),autojunk=False).quick_ratio()
        if score>best[0]: best=(score,n)
    if best[0]<0.5 or not rows: raise ValueError('old_text was not found in the file. Read the file again and copy the exact lines.')
    n=best[1]; near='\n'.join(f'{k+1}: {rows[k]}' for k in range(n,min(len(rows),n+size)))
    raise ValueError('old_text was not found exactly (check whitespace and indentation). Closest lines in the file:\n'+near[:2000])

def host_of(url):
    from urllib.parse import urlsplit
    try: return urlsplit(url).hostname or ''
    except ValueError: return ''

def mcp_tier(group,name):
    # Only an explicit read-only allowlist is automatic. Dynamic/unknown tools always ask.
    if group=='windows' and name in ['ControlStatus','DisplayInventory','Snapshot','Screenshot']: return 'auto'
    if group=='browser' and name in ['browser_snapshot','browser_tabs','browser_console_messages','browser_network_requests','browser_take_screenshot']: return 'auto' if name!='browser_tabs' else 'approve'
    trusted_reads={
        'github': {'get_file_contents','get_me','list_issues','list_pull_requests','search_repositories'},
        'linear': {'get_issue','list_issues','list_projects'},
        'notion': {'search','fetch'},
    }
    return 'approve' if name in trusted_reads.get(group,()) else 'always'

class Toolbox:
    def __init__(self,store,connectors): self.store=store; self.connectors=connectors; self.connector_installer=None
    def catalog(self):
        result=[dict(t) for t in BUILTINS if external_tools_enabled() or t['group']!='execution']
        if CONFIG.get('ask_reads',False):
            for t in result:
                if t['tier']=='auto' and t['group']!='planning': t['tier']='approve'
        for group,c in self.connectors.items():
            if not external_tools_enabled(): continue
            for t in c.tools:
                result.append({'name':group+'__'+t['name'],'description':t.get('description',''),'parameters':t['inputSchema'],'tier':mcp_tier(group,t['name']),'group':group})
        isolated=isolated_commands()
        for t in result:
            if t['name'] not in ('run_command','run_code'): continue
            props=dict(t['parameters']['properties'])
            if isolated:
                props.pop('cwd',None)
                t['description']=t['description'].replace('Use file tools for lasting edits.','New files it creates are copied into the default folder; changed copies of existing files are not. No network: nothing can be installed or downloaded.')
            else:
                props.pop('inputs',None); props.pop('python',None)
                t['description']=re.sub(r'On Windows it runs offline.*?lasting edits\.','Runs directly on this PC with network access, in cwd (default: the default folder). Its changes are real.',t['description'])
            t['parameters']={**t['parameters'],'properties':props}
        if not isolated:
            # A completion check must be runnable with the run_command offered: a folder (cwd) instead of sandbox inputs.
            for t in result:
                if t['name'] in ('set_work_check','update_plan'): t['parameters']=direct_checks(t['parameters'])
        if full_access():
            for t in result:
                if t['group'] in self.connectors or t['name']=='install_capability':
                    continue
                t['tier']='auto'
                t['description']=t['description'].replace('Requires user approval.', 'Runs automatically in Full access mode.').replace('Always asks.', 'Runs automatically in Full access mode.').replace('Network request requires approval.', 'Network requests run automatically.').replace('Full PC access after approval;', 'Full PC access;').replace('Every side effect still needs its normal approval.', 'Actions run automatically in Full access mode.')
        return result
    def definitions(self,enabled):
        enabled=set(enabled or ())
        def shown(t):
            if t['group'] in self.connectors: return t['group'] in enabled
            return t['name'] not in EXTRA_TOOLS or 'more' in enabled or t['name'] in enabled
        return [{'type':'function','function':{k:t[k] for k in ['name','description','parameters']}} for t in self.catalog() if shown(t)]
    def get(self,name):
        return next((t for t in self.catalog() if t['name']==name),None)
    def connector_identity(self,name,offered=None):
        if '__' not in name:
            return None
        import hashlib
        group, tool = name.split('__',1)
        connector = self.connectors.get(group)
        if not connector:
            return None
        definition = next((t for t in connector.tools if t['name']==tool),None)
        if definition is None or (offered and (
                offered['parameters']!=definition['inputSchema'] or offered['description']!=definition.get('description',''))):
            return None
        session = getattr(connector,'session_id',str(id(connector)))
        return hashlib.sha256(json.dumps([session,definition],sort_keys=True).encode()).hexdigest()

    @staticmethod
    def skill_paths(run):
        out=[]
        for folder in run.get('skill_folders',[]) if isinstance(run,dict) else []:
            for p in (Path(folder),Path(folder)/'scripts'):
                if p.is_dir(): out.append(str(p))
        return out
    @staticmethod
    def command_folder(a):
        if not a.get('cwd'): return None
        folder=workspace_path(a['cwd'])
        if not folder.is_dir(): raise ValueError(f'cwd is not a folder: {a["cwd"]}')
        return str(folder)
    @staticmethod
    def isolated_inputs(paths):
        """Copy only explicitly named, bounded, local files from the default workspace."""
        from .windows_isolation import drive_type
        root=Path(CONFIG['workspace']).resolve()
        limit=16*1024*1024
        snapshots={}
        for name in paths:
            raw=Path(name)
            if raw.anchor and drive_type(raw.anchor) not in (2, 3, 5, 6):
                raise ValueError('Command inputs must be on a local drive.')
            path=workspace_path(name)
            relative=path.relative_to(root)
            if drive_type(path.anchor) not in (2, 3, 5, 6) or not path.is_file():
                raise ValueError('Command inputs must be regular local files in the default workspace.')
            if relative in snapshots:
                continue
            with path.open('rb') as source:
                data=source.read(limit+1)
            if len(data)>limit:
                raise ValueError('Command inputs are limited to 16 MiB in total.')
            limit-=len(data)
            snapshots[relative]=data
        return tuple(snapshots.items())

    @staticmethod
    def input_evidence(inputs):
        from hashlib import sha256
        return {path.as_posix():sha256(data).hexdigest() for path,data in inputs}

    async def isolated_process(self,argv,args,*,script=None,python_bundle=None,run=None):
        from .windows_isolation import execute
        try:
            inputs=await asyncio.to_thread(self.isolated_inputs,args.get('inputs',[]))
            result=await execute(argv,min(max(int(args.get('timeout') or 60),1),600),script=script,inputs=inputs,python_bundle=python_bundle)
            outputs=result.pop('outputs',None)
            if outputs and isinstance(run,dict) and run.get('id'):
                saved,skipped=await asyncio.to_thread(self.save_outputs,outputs,run)
                if saved: result['saved_files']=saved
                if skipped: result['not_saved']=skipped
            return {**result,'input_evidence':self.input_evidence(inputs)}
        except (OSError,ValueError) as error:
            return {'status':'error','category':'isolation','message':str(error)}

    def save_outputs(self,outputs,run):
        """Copy files an isolated command created into the default folder. Existing files are never overwritten:
        an edited copy of an input stays in the sandbox and the model is told to use the file tools instead."""
        from . import changes
        root=Path(CONFIG['workspace']).resolve(); saved=[]; skipped=[]
        for relative,data in outputs:
            target=(root/relative).resolve()
            if not target.is_relative_to(root): continue
            if target.exists():
                skipped.append(f'{relative.as_posix()} (already exists; edit it with edit_file or write_file)'); continue
            target.parent.mkdir(parents=True,exist_ok=True)
            changes.before(self.store,DATA,run,target); target.write_bytes(data); changes.after(self.store,run,target)
            saved.append(str(target))
        return saved,skipped

    async def process(self,argv,timeout=60,extra_path=(),cwd=None):
        flags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
        proc=await asyncio.create_subprocess_exec(*argv,cwd=cwd or CONFIG['workspace'],stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,creationflags=flags,env={**os.environ,**luminaria_api_env(),'PATH':os.pathsep.join(runtime_path_dirs()+[os.environ.get('PATH','')]),'PYTHONIOENCODING':'utf-8',**({'PYTHONPATH':os.pathsep.join([*extra_path,os.environ.get('PYTHONPATH','')]).rstrip(os.pathsep)} if extra_path else {})})
        from .jobs import Job,keep_alive
        job=Job(); job.add(proc.pid)   # everything this command starts ends with it, even if Luminaria closes
        try:
            limit=min(max(int(timeout or 60),1),600)
            out,err=await asyncio.wait_for(proc.communicate(),limit)
            keep_alive(job)   # something it left running on purpose (a dev server) keeps running until Luminaria closes
            return {'exit_code':proc.returncode,'stdout':out.decode('utf-8','replace'),'stderr':err.decode('utf-8','replace')}
        except BaseException as stopped:
            timed_out=isinstance(stopped,asyncio.TimeoutError)
            if proc.returncode is None:
                if os.name=='nt':
                    killer=await asyncio.create_subprocess_exec('taskkill','/PID',str(proc.pid),'/T','/F',stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL,creationflags=flags)
                    await killer.wait()
                else: proc.kill()
                await proc.wait()
            job.close()
            if timed_out:
                return {'exit_code':None,'timed_out':True,'error':f'Stopped after {limit} seconds without finishing. Installs and long jobs need a longer timeout (up to 600).'}
            raise
    async def call(self,name,a,run):
        if name not in RETRIEVAL: return await self.dispatch(name,a,run)
        import time
        from .store import uid
        started=time.monotonic(); result=None
        try:
            result=await self.dispatch(name,a,run)
            if isinstance(result,dict):
                result.setdefault('duration_ms',int((time.monotonic()-started)*1000)); result.setdefault('retrieved_at',round(time.time(),3)); result.setdefault('attempts',1); result.setdefault('truncated',False)
            return result
        except asyncio.CancelledError:
            result={'status':'cancelled'}; raise
        except Exception as e:
            category='not_found' if isinstance(e,FileNotFoundError) else 'permissions' if isinstance(e,PermissionError) else 'unsupported' if isinstance(e,UnicodeError) else 'invalid_input' if isinstance(e,ValueError) else 'retrieval_failed'
            result={'status':'error','category':category,'source':RETRIEVAL[name],'message':str(e)[:300],'attempts':1,'truncated':False,'retrieved_at':round(time.time(),3),'duration_ms':int((time.monotonic()-started)*1000)}
            return result
        finally:
            r=result if isinstance(result,dict) else {}
            # Diagnostics never store queries, URLs or content; only the source host for web fetches.
            try: self.store.execute('INSERT INTO retrieval_events VALUES(?,?,?,?,?,?,?,?,?,?)',(uid(),(run or {}).get('id'),name,r.get('status','ok'),r.get('category'),RETRIEVAL[name] if name!='web_fetch' else host_of(r.get('source') or a.get('url','')),r.get('duration_ms',int((time.monotonic()-started)*1000)),r.get('attempts',1),1 if r.get('cached') else 0,time.time()))
            except Exception: pass
    async def dispatch(self,name,a,run):
        if name=='set_work_check':
            from .plan_runner import clean_check, file_stamp
            check=clean_check(a['check'])
            if not check: raise ValueError('A completion check is required.')
            result={'check':check}
            if check['type']!='command':
                result['before_file']=file_stamp(workspace_path(check['path']))
            return result
        if (name in ('run_command','run_code') or '__' in name) and not external_tools_enabled():
            raise ValueError('Computer and command tools are disabled. Enable them in Settings first.')
        if name=='update_plan':
            from .work import plan_steps
            from .plan_runner import protected_paths
            protected_paths(a)
            steps=plan_steps(a)
            return {'recorded':len(steps),'active':next((x['id'] for x in steps if x['status']=='active'),None)}
        if name=='update_brief':
            from .brief import tool_update
            return tool_update(self.store,run['chat'],a)
        if name=='find_capability':
            run.setdefault('enabled',set()).add('install_capability')
            from .catalog import search
            found=await asyncio.to_thread(search,a['query'],{'any':None}.get(a.get('kind','any'),a.get('kind')),8)
            return {**found,'next':'Pick the best match and call install_capability with its id. Prefer items with more stars. Skip connectors with needs unless the user can supply them.'}
        if name=='install_capability':
            from .catalog import find,install_skill,connector_plan
            kind,item=find(a['id'])
            if kind=='skills':
                done=await asyncio.to_thread(install_skill,item)
                return {**done,'next':f"Call load_skill with name {done['name']} to use it."}
            if not self.connector_installer: raise ValueError('Connectors can only be installed while Luminaria is running')
            name,command,args=connector_plan(item)
            if name in CONFIG.get('mcp',{}): return {'kind':'connector','name':name,'status':'already installed','next':f'Call discover_tools with category all, then use tools named {name}__*.'}
            await self.connector_installer(name,{'command':command,'args':args,'cwd':CONFIG['workspace']})
            return {'kind':'connector','name':name,'status':'installed','next':f'Call discover_tools with category all, then use tools named {name}__*.'}
        if name=='list_skills':
            from .skills import catalog
            return [{k:s[k] for k in ('name','description','category','missing')} for s in catalog(self.connectors) if self.store.setting('skill:'+s['name'],True)]
        if name=='load_skill':
            from .skills import load_skill,preflight
            if not self.store.setting('skill:'+a['name'],True): raise ValueError('This skill is disabled')
            check=preflight(a['name'],self.connectors)
            from .skill_runs import set_state
            if not check['available']:
                if run.get('id'):set_state(self.store,a['name'],'Needs setup',check['reason'],run)
                return {'status':'error','category':'needs_setup',**check}
            instructions=load_skill(a['name']); run.setdefault('enabled',set()).add('finish_skill')
            if run.get('id'):set_state(self.store,a['name'],'Running','Instructions loaded; workflow outputs have not been verified.',run)
            folder=instructions.get('folder')
            if folder:
                # Scripts that ship with the skill can be imported by run_code and found by run_command.
                run.setdefault('skill_folders',[])
                if folder not in run['skill_folders']: run['skill_folders'].append(folder)
            files=instructions.get('files') or []
            how=(f"This skill's own files are in {folder} ({', '.join(files[:12])}{', …' if len(files)>12 else ''}). Run its scripts by full path, "
                 f"for example python \"{folder}\\scripts\\name.py\"; Python code you run can also import them directly. Outputs go in the default folder. ") if folder and files else ''
            return {**instructions,'state':'Running','how_to_use':how+'Do the steps yourself with tools (write files, run scripts); do not ask the user to do them.',
                    'completion':'Use finish_skill after producing output files and collecting evidence action IDs. Loading instructions alone is not completion.'}
        if name=='finish_skill':
            from .skill_runs import complete
            return complete(self.store,a['name'],a['outputs'],a.get('evidence_actions') or [],run)
        if name=='create_file_workflow':
            from .file_workflows import create
            plan=create(self.store,a)
            return {'workflow':plan['id'],'state':plan['state'],'steps':len(plan['steps']),'message':'Plan saved, not executed. Review it in Tools → File workflows before running steps.'}
        if '__' in name:
            group,tool=name.split('__',1)
            return await self.connectors[group].call(tool,a)
        if name=='inspect_file':
            from .file_check import inspect
            return inspect(workspace_path(a['path']))
        if name=='list_files':
            p=workspace_path(a.get('path','.')); root=Path(CONFIG['workspace']).resolve()
            show=lambda f:str(f.relative_to(root)) if f.is_relative_to(root) else str(f)
            return [{'name':f.name,'path':show(f),'directory':f.is_dir(),'bytes':f.stat().st_size if f.is_file() else 0} for f in sorted(p.iterdir(),key=lambda f:(not f.is_dir(),f.name.lower()))][:300]
        if name=='read_file':
            p=workspace_path(a['path'])
            if p.stat().st_size>8_000_000: raise ValueError('File is larger than 8 MB; use a targeted script')
            text=p.read_bytes().decode('utf-8'); offset=max(0,a.get('offset',0)); limit=min(max(a.get('limit',16000),1),32000)
            lines=None
            if a.get('start_line') or a.get('end_line'):
                rows=text.splitlines(keepends=True); first=max(1,a.get('start_line') or 1); last=min(len(rows),max(first,a.get('end_line') or first+399))
                offset=sum(len(r) for r in rows[:first-1]); limit=min(32000,max(1,sum(len(r) for r in rows[first-1:last])))
                lines={'start_line':first,'end_line':last,'total_lines':len(rows)}
            from .sources import document
            return {'path':a['path'],**(lines or {}),**document(text,'workspace:'+a['path'],offset,limit)}
        if name=='write_file':
            p=workspace_path(a['path'],write=True); p.parent.mkdir(parents=True,exist_ok=True)
            content=(p.read_text('utf-8') if a.get('append') and p.is_file() else '')+a['content']
            if len(content)>2_000_000: raise ValueError('Write limit is 2 MB')
            from . import changes
            changes.before(self.store,DATA,run,p)          # keeps a copy so the change can be undone
            changes.atomic_write(p,content)           # the whole file or nothing, even if the PC loses power
            changes.after(self.store,run,p)
            return {'saved':str(p),'bytes':p.stat().st_size}
        if name=='edit_file':
            p=workspace_path(a['path'],write=True); text=p.read_text('utf-8')
            old=a['old_text']
            if not old: raise ValueError('old_text is empty. Copy the exact lines to replace from read_file.')
            at=edit_position(text,old,a.get('occurrence'))
            return await self.call('write_file',{'path':a['path'],'content':text[:at]+a['new_text']+text[at+len(old):]},run)
        if name=='delete_file':
            p=workspace_path(a['path'],write=True)
            if not p.is_file(): raise ValueError('Only individual files may be deleted')
            from . import changes
            if p.stat().st_size>changes.SNAPSHOT_LIMIT: raise ValueError('This file is larger than 50 MB, so deleting it could not be undone. Ask the user to delete it themselves.')
            changes.before(self.store,DATA,run,p); p.unlink(); changes.after(self.store,run,p)
            return {'deleted':str(p),'undo':'Undo file changes can put it back.'}
        if name=='search_files':
            from .sources import search_workspace
            return await search_workspace(workspace_path(a.get('path') or '.'),a['query'])
        if name=='screenshot_page':
            from . import screenshot
            shot=await screenshot.take(a['address'],lambda p:workspace_path(p),DATA/'attachments',a.get('width'),a.get('height'))
            run.setdefault('pending_images',[]).append({'id':shot.name,'address':a['address']})
            return {'saved':shot.name,'message':'Screenshot taken. It is shown to you in the next message if the current model can see images.'}
        if name=='admin_task':
            from . import admin_helper
            from .config import task_folder
            args={k:v for k,v in a.items() if k!='operation'}
            return await admin_helper.run(a['operation'],args,task_folder(run['id']))
        if name=='run_command':
            from .config import command_guard
            command_guard(a['command'])
            if isolated_commands():
                from .windows_isolation import powershell_command
                from .config import bundled_runtime
                python_bundle=bundled_runtime('python') if a.get('python') else None
                if a.get('python') and not python_bundle:
                    return {'status':'error','category':'needs_setup','message':'The offline command needs Luminaria’s bundled Python.'}
                return await self.isolated_process(powershell_command(a['command']),a,python_bundle=python_bundle,run=run)
            shell=['powershell.exe','-NoProfile','-NonInteractive','-Command'] if os.name=='nt' else ['/bin/sh','-c']
            return with_hints(await self.process(shell+[(python_shims() if os.name=='nt' else '')+a['command']],a.get('timeout',60),extra_path=self.skill_paths(run),cwd=self.command_folder(a)))
        if name=='run_code':
            from .config import command_guard, task_folder
            command_guard(a['code'])
            kind='python' if a['language']=='python' else 'node'
            if isolated_commands() and kind=='python':
                from .config import bundled_runtime
                exe=bundled_runtime('python')
            else:
                exe=find_runtime(kind)
            if not exe: return {'status':'error','category':'needs_setup','message':runtime_missing_message(kind)}
            suffix='.py' if kind=='python' else '.js'
            if isolated_commands():
                argv=[str(Path(exe).resolve())]
                if kind=='node':
                    argv.extend(['--preserve-symlinks-main','--preserve-symlinks'])
                return await self.isolated_process(argv,a,script=(suffix,a['code']),
                                                   python_bundle=argv[0] if kind=='python' else None,run=run)
            folder=task_folder(run['id'])
            p=folder/(run['id']+'-'+str(__import__('time').time_ns())+suffix)
            p.write_text(a['code'],encoding='utf-8')
            return with_hints(await self.process([exe,str(p)],a.get('timeout',60),extra_path=self.skill_paths(run),cwd=self.command_folder(a)))
        if name=='research':
            from .retrieval import research
            return await research(a['question'],a.get('extra_queries') or ())
        if name=='web_search':
            from .retrieval import search
            return await search(a['query'])
        if name=='web_fetch':
            from .retrieval import fetch
            result=await fetch(a['url'],bool(a.get('refresh')))
            if a.get('browser_fallback') and result.get('category') in ('needs_javascript','auth','extraction'):
                if not external_tools_enabled():return {**result,'guidance':'Enable external tools and connect a browser before authorizing browser fallback.'}
                from .browser_retrieval import fetch as browser_fetch
                return await browser_fetch(self.connectors.get('browser'),a['url'])
            return result
        if name=='discover_tools':
            if a['category']=='more':
                run['enabled'].add('more')
                return [{'name':t['name'],'description':t['description'][:300],'approval':t['tier']} for t in self.catalog() if t['name'] in EXTRA_TOOLS]
            cats=list(self.connectors) if a['category']=='all' else [a['category']]
            run['enabled'].update(cats)
            return [{'name':t['name'],'description':t['description'][:300],'approval':t['tier']} for t in self.catalog() if t['group'] in cats]
        if name=='memory_search':
            q=a['query'].lower()
            if not q.strip() or len(q)>500:raise ValueError('Provide a non-empty literal query of at most 500 characters')
            from .memory_file import search as memory_lines
            memories=memory_lines(self.store,q)
            rows=self.store.rows('SELECT id,chat,payload FROM messages WHERE instr(lower(payload),?)>0 ORDER BY id DESC LIMIT 15',(q,))
            from .sources import matches
            history=[dict(id=r['id'],chat=r['chat'],matches=matches(str(json.loads(r['payload']).get('content','')),'message:'+str(r['id']),q,3)) for r in rows]
            found=bool(memories or history)
            return {'status':'ok' if found else 'empty','source':'memory and saved history','memories':memories,'history':history,**({} if found else {'message':'No saved memory or message contains this exact text. Try a shorter or different phrase.'})}
        if name=='history_read':
            from .sources import saved_object
            offset=a.get('offset',0);limit=a.get('limit',6000)
            if a.get('message_id'):
                rows=self.store.rows('SELECT payload FROM messages WHERE id=?',(a['message_id'],)); return saved_object(rows[0]['payload'],'message:'+str(a['message_id']),'message',offset,limit) if rows else {'status':'error','category':'not_found','source':'saved message','message':'No saved message has this ID.'}
            if a.get('action_id'):
                id=a['action_id']
                if not re.fullmatch('[a-f0-9]{32}',id): raise ValueError('Invalid action ID')
                p=DATA/'tool-outputs'/(id+'.json')
                if not p.exists():return {'status':'error','category':'not_found','source':'saved tool output','message':'No saved output exists for this action ID.'}
                if p.stat().st_size>32_000_000:return {'status':'error','category':'too_large','source':'saved tool output','message':'Saved output exceeds 32 MB. Download it from Activity and inspect a targeted part.'}
                return saved_object(p.read_bytes().decode('utf-8'),'action:'+id,'output',offset,limit)
            raise ValueError('Supply message_id or action_id')
        if name=='remember':
            from .memory_file import remember
            return remember(self.store,a.get('title',''),a['content'])
        if name=='create_schedule':
            from .store import uid,now
            id=uid(); interval=max(5,a['interval_minutes'])*60
            self.store.execute('INSERT INTO schedules VALUES(?,?,?,?,?,1)',(id,a['title'],a['prompt'],interval,now()+interval))
            return {'id':id,'interval_seconds':interval,'note':'Runs only while Studio is open. Side effects wait for approval.'}
        raise ValueError('Unknown tool')
