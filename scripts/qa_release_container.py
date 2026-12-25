"""Exercise a local Linux release image using new labelled volumes and no network.

No host business DB/config mounts. Secrets are generated inside the seed container.
Existing containers/volumes are never adopted, stopped, or removed. This is a local
runtime smoke test, not real provider, DNS, capacity or payment acceptance.
"""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time


SEED = r'''
import base64,json,os,secrets,sqlite3,tempfile
from pathlib import Path
data=Path('/app/data'); private=Path('/run/secrets')
password=secrets.token_urlsafe(40)
settings={
 'SECRET_KEY':secrets.token_hex(32),'DISTRIBUTION_SECRET':secrets.token_hex(32),
 'ADMIN_USERNAME':'release-review','ADMIN_PASSWORD':password,
 'DISTRIBUTION_CREDENTIAL_KEYS':json.dumps({'qa':base64.b64encode(secrets.token_bytes(32)).decode()}),
 'DISTRIBUTION_CREDENTIAL_ACTIVE_KEY':'qa','RELEASE_MAIN_HOST':'main.release-review.example.net',
 'DISTRIBUTION_MANAGED_DOMAIN':'shops.release-review.example.net','DISTRIBUTION_INGRESS_IPS':'8.8.8.8',
 'DISTRIBUTION_ENABLED':'true','DISTRIBUTION_COOKIE_SECURE':'true',
 'DISTRIBUTION_SHOPS_READY':'false','DISTRIBUTION_REGISTRATION_ENABLED':'false',
 'DISTRIBUTION_ACCOUNT_MAINTENANCE_ENABLED':'true','DISTRIBUTION_NOTIFICATION_WORKER_ENABLED':'true',
 'DISTRIBUTION_DOMAIN_WORKER_ENABLED':'true','DISTRIBUTION_CLEANUP_ENABLED':'true',
 'DISTRIBUTION_CLEANUP_APPROVED_CLOUDS':'夸克网盘','DISTRIBUTION_REPORT_EXPORT_ENABLED':'true',
 'DISTRIBUTION_SCHEDULER_HEALTH_REQUIRED':'true','DISTRIBUTION_REMOTE_RECOVERY_ENABLED':'false',
 'DEBUG':'false','FLASK_DEBUG':'false',
 'ADMIN_RESET_PASSWORD':'','FORCE_RESET_PASSWORD':'','PYTHON_DOTENV_DISABLED':'1'}
os.environ.update(settings)
database=data/'pan_relay.db'
with sqlite3.connect(database) as conn:
 conn.executescript(Path('schema_sqlite.sql').read_text())
from src.db.distribution import migrate,transaction
migrate(database,settings['RELEASE_MAIN_HOST'])
from werkzeug.security import generate_password_hash
admin={'username':'release-review','password_hash':generate_password_hash(password),
 'auth_version':secrets.token_hex(16),'is_default_password':False}
with transaction(database) as conn:
 conn.execute("INSERT INTO system_config(config_key,config_value) VALUES('admin_auth_config',?)",(json.dumps(admin),))
 conn.execute("INSERT INTO system_config(config_key,config_value) VALUES('storage_cleanup_config',?)",(json.dumps({'enabled':False}),))
with sqlite3.connect(database) as conn: conn.execute('PRAGMA journal_mode=WAL')
from src.db.distribution import read_connection
from src.services.agent_account_service import create_account
from src.services.distribution_admin_service import adjust_points
from src.services.tenant_service import register_agent
from scripts.distribution_restore_rehearsal import rehearse_restore
from scripts.migrate_distribution import backup_database
secret=settings['DISTRIBUTION_SECRET']
owner=register_agent('backup.fixture',secrets.token_urlsafe(32),secrets.token_hex(16),
 settings['DISTRIBUTION_MANAGED_DOMAIN'],secret,path=database)['tenant_id']
with read_connection(database) as conn:
 actor=conn.execute('SELECT id FROM agent_users WHERE tenant_id=?',(owner,)).fetchone()[0]
create_account(owner,{'cloud_name':'夸克网盘','account_name':'Isolated fixture',
 'credential':'synthetic-never-a-cloud-secret','extra_data':None},actor,path=database,
 request_key=secrets.token_hex(16),request_secret=secret)
adjust_points(owner,10,'Isolated backup fixture','admin:release-review',secrets.token_hex(16),database)
with tempfile.TemporaryDirectory(prefix='pan-restore-') as temp:
 backup=Path(temp)/'backup.db'
 backup_database(database,backup)
 restore=rehearse_restore(backup,Path(temp)/'restored.db')
 if not restore['ok'] or restore['credential_status']!='verified': raise RuntimeError('RESTORE_REHEARSAL_FAILED')
private.mkdir(exist_ok=True)
runtime=private/'pan_relay_runtime'
runtime.write_text('\n'.join(name+'='+json.dumps(value,ensure_ascii=False) for name,value in settings.items())+'\n')
for folder in (data,private,Path('/app/logs')):
 os.chown(folder,10001,10001);os.chmod(folder,0o700)
for path in (runtime,*data.iterdir()):
 os.chown(path,10001,10001);os.chmod(path,0o600)
from src.db.distribution import SCHEMA_VERSION
print(json.dumps({'seeded':True,'schema':SCHEMA_VERSION,'synthetic_only':True,'offline_restore':restore}))
'''

SCHEDULER_PROBE = r'''
import json,secrets,time
from src.db.storage_cleanup_jobs import latest,submit
from src.db.system_configs import set_config_value
from src.services.scheduler_service import applied_storage_cleanup_interval
before=applied_storage_cleanup_interval()
if before!={'seconds':43200}: raise RuntimeError('INITIAL_INTERVAL_MISSING')
if not set_config_value('storage_cleanup_config',{'enabled':False,'auto_cleanup_interval_hours':3}):
 raise RuntimeError('SCHEDULE_UPDATE_FAILED')
run=submit(secrets.token_hex(16),'all')
if run['status']!='queued': raise RuntimeError('MANUAL_CLEANUP_NOT_QUEUED')
deadline=time.monotonic()+35
while time.monotonic()<deadline:
 after=applied_storage_cleanup_interval()
 result=latest()
 if after=={'seconds':10800} and result['id']==run['id'] and result['status']=='disabled':
  print(json.dumps({'before_seconds':before['seconds'],'after_seconds':after['seconds'],
   'manual_status':result['status']}))
  break
 time.sleep(.25)
else: raise RuntimeError('SCHEDULER_DID_NOT_APPLY_CONFIG_AND_CONSUME_QUEUE')
'''

RUNTIME_PROBE = r'''
import gzip,io,importlib.util,json,os,socket,sqlite3,ssl,sys,zipfile,zlib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
inventory=json.loads(Path('/app/runtime-inventory.json').read_text())
release=dict(line.split('=',1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line and not line.startswith('#'))
payload=b'Pan-Relay native runtime\x00'*100
assert gzip.decompress(gzip.compress(payload)) == payload
buffer=io.BytesIO()
with zipfile.ZipFile(buffer,'w',compression=zipfile.ZIP_DEFLATED) as archive:archive.writestr('probe.txt',payload)
with zipfile.ZipFile(buffer) as archive:assert archive.read('probe.txt') == payload
assert any(item[4][0]=='127.0.0.1' for item in socket.getaddrinfo('localhost',0,socket.AF_INET))
assert datetime(2026,10,23,tzinfo=ZoneInfo('Asia/Shanghai')).utcoffset().total_seconds()==28800
c=sqlite3.connect(':memory:')
print(json.dumps({'python':sys.version.split()[0],'sqlite':sqlite3.sqlite_version,
 'source_id':c.execute('select sqlite_source_id()').fetchone()[0],'uid':os.getuid(),
 'pip_present':importlib.util.find_spec('pip') is not None,
 'setuptools_present':importlib.util.find_spec('setuptools') is not None,
 'bzip2_present':importlib.util.find_spec('_bz2') is not None,
 'mount_present':any(Path(p).exists() for p in ('/usr/bin/mount','/bin/mount')),
 'package_inventory_present':bool(inventory['packages']) and Path('/lib/apk/db/installed').is_file(),
 'os_family':release['ID'].strip('"'),'os_version':release['VERSION_ID'].strip('"'),
 'musl_loader':any('ld-musl-' in p for p in inventory['shared_libraries']),
 'openssl':ssl.OPENSSL_VERSION,'ca_certificates':len(ssl.create_default_context().get_ca_certs()),
 'openssl_packages':{name:inventory['packages'][name]['V'] for name in ('libssl3','libcrypto3')},
 'zlib':zlib.ZLIB_RUNTIME_VERSION,'zlib_package':inventory['packages'].get('zlib',{}).get('V'),
 'removed_packages_absent':not bool(set(inventory['packages']) & {'bzip2','bzip2-libs','glibc','libc6','dash'}),
 'compression_roundtrips':True,'localhost_resolution':True,'timezone':True}))
'''


def apk_version_at_least(version, minimum):
    # Some APK versions omit the zero patch component, for example zlib 1.4-r0.
    parts = re.fullmatch(r"([0-9]+)\.([0-9]+)(?:\.([0-9]+))?-r([0-9]+)", version or "")
    return parts is not None and tuple(int(value or 0) for value in parts.groups()) >= minimum


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image',required=True)
    parser.add_argument('--output',required=True)
    args=parser.parse_args(argv)
    output=Path(args.output)
    if not output.is_absolute() or output.exists():
        parser.error('output must be an absolute new file')
    label='pan-relay.release-review='+secrets.token_hex(12)
    prefix='pan-release-qa-'+secrets.token_hex(5)
    containers=[]; volumes=[]
    report={'passed':False,'release_approved':False,'synthetic_only':True,'network':'none','roles':{}}
    def docker(*parts, input=None, timeout=90, required=True):
        result=subprocess.run(['docker',*parts],input=input,text=True,encoding='utf-8',errors='replace',
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
        if required and result.returncode:
            raise RuntimeError('DOCKER_COMMAND_FAILED:'+str(parts[0]))
        return result
    def belongs(kind,name):
        value=docker(kind,'inspect',name,'--format','{{json .Labels}}' if kind=='volume' else '{{json .Config.Labels}}',required=False)
        if value.returncode:return False
        values=json.loads(value.stdout) or {}
        return values.get('pan-relay.release-review')==label.split('=',1)[1]
    def exec_json(name,*parts,required=True,environment=None):
        inject=[]
        for key,value in (environment or {}).items():
            inject+=['--env',key+'='+value]
        result=docker('exec',*inject,name,*parts,required=required)
        return json.loads(result.stdout.strip().splitlines()[-1])
    try:
        if os.getenv('DOCKER_HOST') and not os.environ['DOCKER_HOST'].startswith(('npipe://','unix://')):
            raise RuntimeError('LOCAL_DOCKER_CONTEXT_REQUIRED')
        context=docker('context','show').stdout.strip()
        endpoint=json.loads(docker('context','inspect',context,'--format','{{json .Endpoints.docker.Host}}').stdout)
        if not endpoint.startswith(('npipe://','unix://')):
            raise RuntimeError('LOCAL_DOCKER_CONTEXT_REQUIRED')
        image=json.loads(docker('image','inspect',args.image).stdout)[0]
        if image.get('Os')!='linux' or not re.fullmatch(r'sha256:[a-f0-9]{64}',image['Id']):
            raise RuntimeError('LOCAL_LINUX_IMAGE_REQUIRED')
        image_id=image['Id']; report['image_id']=image_id
        for suffix in ('state','private','logs'):
            name=prefix+'-'+suffix
            if docker('volume','inspect',name,required=False).returncode==0:
                raise RuntimeError('NEW_REVIEW_VOLUME_REQUIRED')
            docker('volume','create','--label',label,name)
            volumes.append(name)
        mounts=['--mount','type=volume,source='+volumes[0]+',target=/app/data',
                '--mount','type=volume,source='+volumes[1]+',target=/run/secrets',
                '--mount','type=volume,source='+volumes[2]+',target=/app/logs']
        fixed=['--env','PYTHON_DOTENV_DISABLED=1','--env','SQLITE_DB_PATH=/app/data/pan_relay.db',
               '--env','DISTRIBUTION_DB_PATH=/app/data/pan_relay.db',
               '--env','RELEASE_IMAGE=review.local/pan-relay@'+image_id]
        seed=docker('run','--rm','-i','--network','none','--user','0:0',*mounts,*fixed,
                    '--entrypoint','python',image_id,'-',input=SEED)
        report['seed']=json.loads(seed.stdout.strip().splitlines()[-1])
        # Runtime secrets are read-only; writable volumes contain synthetic data.
        mounts[3]='type=volume,source='+volumes[1]+',target=/run/secrets,readonly'
        def start(role):
            name=prefix+'-'+role
            health= ('python -c "import urllib.request;urllib.request.urlopen(\'http://127.0.0.1:'+
                     ('5004/internal/readyz' if role=='web' else '5008/healthz')+'\',timeout=3).close()"') if role in {'web','permission'} else 'python scripts/check_worker_health.py --role '+role
            docker('run','--detach','--name',name,'--label',label,'--network','none','--read-only',
                   '--user','10001:10001','--cap-drop','ALL','--security-opt','no-new-privileges:true',
                   '--tmpfs','/tmp:rw,noexec,nosuid,size=128m','--stop-timeout','30',
                   '--health-cmd',health,'--health-interval','5s','--health-timeout','4s','--health-start-period','10s','--health-retries','2',
                   *mounts,*fixed,image_id,role)
            containers.append(name)
            return name
        def healthy(name,timeout=55):
            deadline=time.monotonic()+timeout
            while time.monotonic()<deadline:
                value=json.loads(docker('inspect',name,'--format','{{json .State}}').stdout)
                if not value['Running']:raise RuntimeError('ROLE_EXITED_BEFORE_READY')
                if value.get('Health',{}).get('Status')=='healthy':return
                time.sleep(.5)
            raise RuntimeError('ROLE_HEALTH_TIMEOUT')
        web=start('web');healthy(web)
        for role in ('delivery','maintenance','notifications','domains','permission','cleanup','reports','scheduler'):
            name=start(role);healthy(name)
            report['roles'][role]={'healthy':True}
        report['roles']['web']={'healthy':True}
        report['runtime']=exec_json(web,'python','-c',RUNTIME_PROBE)
        runtime=report['runtime']
        expected_runtime=json.loads((Path(__file__).resolve().parents[1]/'deploy/python-base.lock.json').read_text())
        if (any(runtime[k] for k in ('pip_present','setuptools_present','mount_present','bzip2_present'))
                or not all(runtime[k] for k in ('package_inventory_present','removed_packages_absent','musl_loader'))
                or runtime['os_family']!=expected_runtime['os'] or not runtime['os_version'].startswith(expected_runtime['os_version']+'.')
                or runtime['python']!=expected_runtime['python'] or runtime['ca_certificates']<50
                or not apk_version_at_least(runtime['zlib_package'], (1, 3, 2, 1))
                or not all(apk_version_at_least(version, (3, 5, 9, 1))
                           for version in runtime['openssl_packages'].values())):
            raise RuntimeError('MINIMAL_RUNTIME_INVARIANT_FAILED')
        # docker exec does not inherit the launcher's subsequently loaded env.
        # Inject only these known synthetic switches, never the secret file.
        switches={name:'true' for name in ('DISTRIBUTION_ENABLED','DISTRIBUTION_ACCOUNT_MAINTENANCE_ENABLED',
            'DISTRIBUTION_NOTIFICATION_WORKER_ENABLED','DISTRIBUTION_DOMAIN_WORKER_ENABLED',
            'DISTRIBUTION_CLEANUP_ENABLED','DISTRIBUTION_REPORT_EXPORT_ENABLED','DISTRIBUTION_SCHEDULER_HEALTH_REQUIRED')}
        monitor=exec_json(web,'python','scripts/distribution_monitor.py','--database','/app/data/pan_relay.db',
                          required=False,environment=switches)
        report['monitor']=monitor
        if monitor['status']!='ok':raise RuntimeError('RUNTIME_MONITOR_NOT_HEALTHY')
        for row in monitor['workers']:
            if not row['healthy']:raise RuntimeError('WORKER_RECEIPT_NOT_HEALTHY')
        report['scheduler_cleanup']=exec_json(web,'python','-c',SCHEDULER_PROBE,
                             environment={'PAN_RELAY_RELEASE_CREDENTIALS':'1'})
        delivery=prefix+'-delivery'
        docker('kill','--signal','KILL',delivery)
        time.sleep(32)
        probe=exec_json(web,'python','scripts/check_worker_health.py','--role','delivery',required=False)
        if probe['healthy'] or probe['status']!='stale':raise RuntimeError('KILLED_WORKER_NOT_DETECTED')
        report['kill_detected']=True
        docker('start',delivery);healthy(delivery)
        report['restart_recovered']=True
        for name in reversed(containers):
            docker('stop','--time','25',name,timeout=35)
            state=json.loads(docker('inspect',name,'--format','{{json .State}}').stdout)
            if state['Running'] or state.get('OOMKilled') or state['ExitCode'] not in (0,130):
                raise RuntimeError('ROLE_DID_NOT_STOP_CLEANLY')
        report['all_roles_stopped']=True
        report['passed']=True
    except Exception as exc:
        report['error']=str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__
    finally:
        report['cleanup_errors']=[]
        for name in reversed(containers):
            try:
                if belongs('container',name):
                    result=docker('rm','--force',name,required=False)
                    if result.returncode:report['cleanup_errors'].append('container')
            except Exception:
                report['cleanup_errors'].append('container-inspect-unavailable')
        for name in reversed(volumes):
            try:
                if belongs('volume',name):
                    result=docker('volume','rm',name,required=False)
                    if result.returncode:report['cleanup_errors'].append('volume')
            except Exception:
                report['cleanup_errors'].append('volume-inspect-unavailable')
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_text(json.dumps(report,indent=2)+'\n',encoding='utf-8')
        print(json.dumps({'passed':report['passed'],'release_approved':False,'report':str(output)}))
    return 0 if report['passed'] and not report['cleanup_errors'] else 1


if __name__=='__main__':raise SystemExit(main())
