#!/usr/bin/env python3
"""Low-traffic CF latency selection; private credentials never leave the VPS."""
import argparse, base64, copy, csv, fcntl, hashlib, ipaddress, json, os, pathlib
import random, re, shutil, socket, ssl, subprocess, tempfile, time, urllib.request

ROOT=pathlib.Path('/root/private-subscriptions')
EXPORT='/usr/local/sbin/export-private-subscriptions'
FIXED_REF_URL='https://api.github.com/repos/ywsqbw1234/vps-tools/git/ref/heads/main'
FIXED_URL='https://raw.githubusercontent.com/ywsqbw1234/vps-tools/{commit}/cf_fixed_ip.txt'
RULES_URL='https://raw.githubusercontent.com/ywsqbw1234/vps-tools/main/cf_custom_rules.txt'
RANGES_URL='https://www.cloudflare.com/ips-v4/'
JP_NODE='JP-CF-WS'

def rule_parts(line):
    parts=[];start=0;depth=0
    for i,char in enumerate(line):
        if char=='(':depth+=1
        elif char==')':
            depth-=1
            if depth<0:raise ValueError('Unbalanced rule parentheses')
        elif char==',' and depth==0:parts.append(line[start:i].strip());start=i+1
    if depth:raise ValueError('Unbalanced rule parentheses')
    parts.append(line[start:].strip())
    if any(not p for p in parts):raise ValueError('Empty rule field')
    return parts

def validate_condition(parts):
    kind=parts[0]
    if kind in ('AND','OR','NOT'):
        if len(parts)!=2 or not parts[1].startswith('(') or not parts[1].endswith(')'):
            raise ValueError('Invalid logical rule')
        children=rule_parts(parts[1][1:-1])
        if (kind=='NOT' and len(children)!=1) or (kind!='NOT' and len(children)<2):
            raise ValueError('Invalid logical operands')
        for child in children:
            if not child.startswith('(') or not child.endswith(')'):raise ValueError('Invalid nested rule')
            validate_condition(rule_parts(child[1:-1]))
        return
    if len(parts)!=2:raise ValueError('Invalid rule fields')
    value=parts[1]
    if kind in ('IP-CIDR','IP-CIDR6','SRC-IP-CIDR'):
        net=ipaddress.ip_network(value,strict=False)
        if kind=='IP-CIDR6' and net.version!=6:raise ValueError('Expected IPv6 CIDR')
    elif kind in ('DOMAIN','DOMAIN-SUFFIX'):
        if not re.fullmatch(r'[A-Za-z0-9_\-\u0080-\uffff]+(?:\.[A-Za-z0-9_\-\u0080-\uffff]+)*',value):raise ValueError('Invalid domain')
    elif kind in ('DST-PORT','SRC-PORT'):
        for item in value.split('/'):
            bounds=item.split('-')
            if len(bounds)>2 or any(not b.isdigit() or not 1<=int(b)<=65535 for b in bounds):raise ValueError('Invalid port')
            if len(bounds)==2 and int(bounds[0])>int(bounds[1]):raise ValueError('Reversed port range')
    elif kind=='NETWORK':
        if value not in ('TCP','UDP'):raise ValueError('Invalid network')
    elif kind=='GEOIP':
        if not re.fullmatch(r'[A-Za-z]{2}|LAN',value):raise ValueError('Invalid GEOIP code')
    elif kind not in ('PROCESS-NAME','PROCESS-PATH','DOMAIN-KEYWORD'):
        raise ValueError('Unsupported rule type: '+kind)

def parse_rules(text,valid):
    rules=[]
    for number,line in enumerate(text.splitlines(),1):
        line=line.strip()
        if not line or line.startswith('#'):continue
        try:
            if len(line)>4096 or any(ord(c)<32 for c in line):raise ValueError('Invalid rule characters/length')
            parts=rule_parts(line)
            if parts[-1]=='no-resolve':
                if parts[0] not in ('IP-CIDR','IP-CIDR6','SRC-IP-CIDR','GEOIP'):raise ValueError('Invalid no-resolve option')
                parts=parts[:-1]
            if len(parts)<2 or parts[-1] not in valid:raise ValueError('Unknown rule target')
            if parts[0]=='MATCH':
                if len(parts)!=2:raise ValueError('Invalid MATCH')
            else:validate_condition(parts[:-1])
        except (ValueError,RecursionError) as exc:
            raise ValueError('Rules line '+str(number)+': '+str(exc)) from None
        rules.append(line)
    if not rules or len(rules)>5000 or not rules[-1].startswith('MATCH,') or any(r.startswith('MATCH,') for r in rules[:-1]):
        raise ValueError('Rules require exactly one final MATCH')
    return rules

def load_rules(existing,valid):
    try:text=fetch(RULES_URL+'?t='+str(int(time.time())))
    except (OSError,ValueError):
        print('[cfsub] Rules download failed; retaining current rules',flush=True)
        return parse_rules('\n'.join(existing),valid)
    try:return parse_rules(text,valid)
    except ValueError as exc:
        print('[cfsub] '+str(exc)+'; retaining current rules',flush=True)
        return parse_rules('\n'.join(existing),valid)

def parse_fixed(text):
    result=[];seen=set()
    for number,line in enumerate(text.splitlines(),1):
        line=line.strip()
        if not line or line.startswith('#'):continue
        bits=line.split();target=bits[-1];label=' '.join(bits[:-1])
        if len(label)>80:raise ValueError('Fixed label too long on line '+str(number))
        host,sep,port=target.rpartition(':')
        if not sep:host,port=target,'443'
        if not port.isdigit() or not 1<=int(port)<=65535:raise ValueError('Invalid port on line '+str(number))
        try:
            ip=ipaddress.ip_address(host)
            if ip.version!=4 or not ip.is_global:raise ValueError('Fixed IP must be public IPv4')
        except ValueError:
            if re.fullmatch(r'[0-9.]+',host) or not re.fullmatch(r'(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}',host):
                raise ValueError('Invalid public IPv4/domain on line '+str(number))
        key=(host.lower(),int(port))
        if key in seen:continue
        seen.add(key);result.append((label,host,int(port)))
    if not result:raise ValueError('Fixed list is empty; previous subscription retained')
    if len(result)>100:raise ValueError('At most 100 fixed entries are allowed')
    return result

def replace_group_nodes(template,names):
    result=copy.deepcopy(template)
    for group in result['proxy-groups']:
        members=group.get('proxies',[]);updated=[];inserted=False
        for name in members:
            if name.startswith(('DE-FIX','DE-CF')):
                if not inserted:updated.extend(names);inserted=True
            else:updated.append(name)
        group['proxies']=updated
    return result


def parse_fixed_config(text):
    """Parse the Japan override separately from German fixed nodes."""
    fixed_lines = []
    japan_lines = []
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0] == JP_NODE:
            if len(fields) != 2:
                raise ValueError(f'Use {JP_NODE} <address[:port]> on one line')
            japan_lines.append(line)
        else:
            fixed_lines.append(line)
    if len(japan_lines) > 1:
        raise ValueError(f'Only one {JP_NODE} line is allowed')
    japan_endpoint = parse_fixed(japan_lines[0])[0][1:] if japan_lines else None
    return parse_fixed('\n'.join(fixed_lines)), japan_endpoint


def update_japan_endpoint(extra_nodes, endpoint):
    nodes = copy.deepcopy(extra_nodes)
    matches = [node for node in nodes if node['name'] == JP_NODE and node.get('type') == 'vmess']
    if len(matches) != 1:
        raise ValueError(f'Expected one existing {JP_NODE} VMess node')
    matches[0]['server'], matches[0]['port'] = endpoint
    return nodes

def fetch(url):
    request=urllib.request.Request(url,headers={'Cache-Control':'no-cache','User-Agent':'private-cf-updater/1'})
    with urllib.request.urlopen(request,timeout=20) as response:
        data=response.read(131073)
    if len(data)>131072:raise ValueError('Source file too large')
    return data.decode('utf-8-sig')

def fetch_fixed():
    # Resolve main first so the raw download cannot return a different commit.
    ref = json.loads(fetch(f'{FIXED_REF_URL}?t={time.time_ns()}'))
    try:
        commit = ref['object']['sha']
    except (KeyError, TypeError):
        raise ValueError('GitHub returned no main commit') from None
    if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('GitHub returned an invalid main commit')
    return fetch(FIXED_URL.format(commit=commit)), commit


def probe(host,port,domain,path):
    """Validate TLS and WS upgrade, without sending VMess credentials."""
    try:
        addresses=socket.getaddrinfo(host,port,socket.AF_INET,socket.SOCK_STREAM)
        address=addresses[0][4][0]
        if not ipaddress.ip_address(address).is_global:return False
        key=base64.b64encode(os.urandom(16)).decode()
        expected=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        with socket.create_connection((address,port),timeout=5) as sock:
            with ssl.create_default_context().wrap_socket(sock,server_hostname=domain) as tls:
                tls.settimeout(5)
                req='GET '+path+' HTTP/1.1\r\nHost: '+domain+'\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: '+key+'\r\nSec-WebSocket-Version: 13\r\n\r\n'
                tls.sendall(req.encode());data=b''
                while b'\r\n\r\n' not in data and len(data)<16384:
                    part=tls.recv(4096)
                    if not part:break
                    data+=part
                header=data.decode('latin1');lines=header.split('\r\n')
                headers={k.lower():v.strip() for l in lines[1:] if ':' in l for k,v in [l.split(':',1)]}
                return ' 101 ' in lines[0] and headers.get('sec-websocket-accept')==expected
    except (OSError,ValueError):return False

def regional_candidates():
    cache = ROOT / 'region-cache'
    cache.mkdir(exist_ok=True, mode=0o700)
    endpoints = set()
    for region in ('jp', 'tw', 'hk', 'sg'):
        cached = cache / (region + '.txt')
        try:
            data = fetch('https://776771.xyz/' + region + '.txt')
            parsed = parse_region(data)
            temporary = cached.with_suffix('.tmp')
            temporary.write_text(data)
            temporary.replace(cached)
        except (OSError, ValueError):
            if not cached.exists():
                raise ValueError('Regional list unavailable: ' + region)
            parsed = parse_region(cached.read_text(encoding='utf-8-sig'))
            print('[cfsub] Using cached', region, time.strftime('%Y-%m-%d', time.localtime(cached.stat().st_mtime)), flush=True)
        endpoints.update(parsed)
    return sorted(endpoints)


def parse_region(text):
    endpoints = set()
    for line in text.splitlines():
        address = line.partition('#')[0].strip()
        if not address:
            continue
        host, _, port = address.partition(':')
        try:
            ip = ipaddress.IPv4Address(host)
            port = int(port or '443')
        except ValueError:
            continue
        if ip.is_global and not ip.is_multicast and 1 <= port <= 65535:
            endpoints.add((str(ip), port))
    if not endpoints:
        raise ValueError('Regional list contains no public IPv4 endpoints')
    return endpoints


def shortlist(endpoints, count, domain, path):
    from concurrent.futures import ThreadPoolExecutor
    def measure(endpoint):
        start = time.monotonic()
        if probe(*endpoint, domain, path):
            return time.monotonic() - start, endpoint
    with ThreadPoolExecutor(max_workers=6) as pool:
        ranked = sorted(result for result in pool.map(measure, endpoints) if result)
    chosen = {}
    for _, endpoint in ranked:
        chosen.setdefault(endpoint[0], endpoint)
        if len(chosen) == count:
            return list(chosen.values())
    raise ValueError('Only %d working IPs in pool; need %d' % (len(chosen), count))


def download_speed(endpoint):
    host, port = endpoint
    size = 512 * 1024
    result = subprocess.run(['curl', '--silent', '--noproxy', '*', '--connect-timeout', '4',
        '--max-time', '12', '--connect-to', 'speed.cloudflare.com:443:%s:%d' % (host, port),
        '-o', '/dev/null', '-w', '%{http_code} %{size_download} %{speed_download}',
        'https://speed.cloudflare.com/__down?bytes=%d&t=%d' % (size, time.time_ns())],
        capture_output=True, text=True)
    fields = result.stdout.split()
    if result.returncode == 0 and len(fields) == 3 and fields[:2] == ['200', str(size)]:
        return float(fields[2])
    return 0



def build_nodes(current,live,fixed,auto):
    native=next(n for n in current if n['name'].startswith(('DE-FIX','DE-CF')))
    inbound=next(i for i in live['inbounds'] if i['tag']=='vmess-ws-native')
    native=copy.deepcopy(native);native['uuid']=inbound['users'][0]['uuid'];native['ws-opts']['path']=inbound['transport']['path']
    nodes=[]
    for index,(label,host,port) in enumerate(fixed,1):
        node=copy.deepcopy(native);node.update(name='DE-FIX%02d'%index+('-'+label if label else ''),server=host,port=port);nodes.append(node)
    for index,endpoint in enumerate(auto,1):
        host,port = (endpoint,443) if isinstance(endpoint,str) else endpoint
        node=copy.deepcopy(native);node.update(name='DE-CF%02d'%index,server=host,port=port);nodes.append(node)
    fixed_by_label={label:(host,port) for label,host,port in fixed}
    for n in current:
        if n['name'].startswith('CF-WARP-'):
            n=copy.deepcopy(n);label={'CF-WARP-yx':'yx','CF-WARP-japan2':'japan2'}.get(n['name'])
            if label in fixed_by_label:n['server'],n['port']=fixed_by_label[label]
            nodes.append(n)
    return nodes

def run(args):
    os.umask(0o077)
    if os.geteuid()!=0:raise ValueError('Run this command as root on the German VPS')
    with (ROOT/'update.lock').open('w') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ValueError('An IP update is already running')
        cache=ROOT/'fixed-ip-cache.txt'
        if args.rules_only:
            fixed_text=cache.read_text() if cache.exists() else ''
            source='unchanged (rules only)'
        elif args.fixed_file:
            fixed_text=pathlib.Path(args.fixed_file).read_text();source='local override'
        else:
            try:
                fixed_text, commit = fetch_fixed()
                source = f'GitHub commit {commit[:12]}'
            except (OSError, ValueError) as error:
                if not cache.exists():
                    raise ValueError(f'GitHub fixed list fetch failed ({error}); no validated cache exists') from None
                print(f'[cfsub] WARNING: GitHub fixed list fetch failed ({error}); using cached addresses', flush=True)
                fixed_text = cache.read_text()
                source = 'last validated local cache'
        fixed, japan_endpoint = ([], None) if args.rules_only else parse_fixed_config(fixed_text)
        current=json.loads((ROOT/'cf-proxies.json').read_text());live=json.loads(pathlib.Path('/etc/sing-box-cf/config.json').read_text())
        if args.rules_only:fixed=[('',n['server'],n['port']) for n in current if n['name'].startswith('DE-FIX')]
        original_template=json.loads((ROOT/'routing-template.json').read_text())
        original_extra=(ROOT/'extra-proxies.json').read_bytes() if (ROOT/'extra-proxies.json').exists() else None
        extra_nodes = json.loads(original_extra) if original_extra is not None else []
        updated_extra = update_japan_endpoint(extra_nodes, japan_endpoint) if japan_endpoint else extra_nodes
        japan_changed = updated_extra != extra_nodes
        if japan_endpoint:
            print(f'[cfsub] {JP_NODE}: {japan_endpoint[0]}:{japan_endpoint[1]}', flush=True)
        native=next(i for i in live['inbounds'] if i['tag']=='vmess-ws-native')
        path=native['transport']['path'];domain=next(n for n in current if n['name'].startswith(('DE-FIX','DE-CF')))['servername']
        print('[cfsub] Fixed entries:',len(fixed),'source:',source,flush=True)
        with tempfile.TemporaryDirectory(prefix='cf-update-',dir=ROOT) as temp:
            stage=pathlib.Path(temp)
            if args.fixed_only or args.rules_only:
                auto=[(n['server'],n['port']) for n in current if n['name'].startswith('DE-CF')]
            else:
                nets=[ipaddress.ip_network(x.strip()) for x in fetch(RANGES_URL).splitlines() if x.strip()]
                if not nets or any(n.version!=4 or not n.is_global for n in nets):raise ValueError('Invalid Cloudflare ranges')
                fixed_ips={host for _,host,_ in fixed}
                candidates=[n['server'] for n in current if n['name'].startswith('DE-CF') and n['server'] not in fixed_ips and any(ipaddress.ip_address(n['server']) in net for net in nets)]
                rng=random.SystemRandom();attempts=0
                while len(candidates)<args.candidates and attempts<args.candidates*20:
                    attempts+=1;net=nets[attempts%len(nets)];ip=str(net.network_address+rng.randrange(1,net.num_addresses-1))
                    if ip not in candidates and ip not in fixed_ips:candidates.append(ip)
                candidates=candidates[:args.candidates]
                regional = [ep for ep in regional_candidates() if ep[0] not in fixed_ips]
                print('[cfsub] Testing regional endpoints:', len(regional), flush=True)
                first = shortlist(regional, args.keep_top, domain, path)
                used = {host for host, _ in first}
                official = [(ip,443) for ip in candidates if ip not in used]
                second = shortlist(official, args.keep_top, domain, path)
                print('[cfsub] Download comparison:', len(first), '+', len(second), flush=True)
                measured = sorted(((download_speed(ep), ep) for ep in first + second), reverse=True)
                auto = [ep for speed, ep in measured if speed > 0][:args.keep_top]
                if len(auto) < args.keep_top:
                    raise ValueError('Too few successful download tests; previous subscription retained')
            nodes=current if args.rules_only else build_nodes(current,live,fixed,auto)
            names=[n['name'] for n in nodes if n['name'].startswith(('DE-FIX','DE-CF'))]
            template=copy.deepcopy(original_template) if args.rules_only else replace_group_nodes(original_template,names)
            targets={n['name'] for n in nodes}|{g['name'] for g in template['proxy-groups']}|{'DIRECT','REJECT','DE-HY2-直连','DE-HY2-15M','DE-HY2-30M'}
            targets.update(n['name'] for n in updated_extra)
            template['rules']=load_rules(original_template['rules'],targets)
            print('[cfsub] Complete routing rules:',len(template['rules']),flush=True)
            (stage/'cf-proxies.json').write_text(json.dumps(nodes,ensure_ascii=False));(stage/'routing-template.json').write_text(json.dumps(template,ensure_ascii=False))
            if original_extra is not None:
                extra_file = stage / 'extra-proxies.json'
                extra_file.write_bytes(original_extra)
                if japan_changed:
                    extra_file.write_text(json.dumps(updated_extra, ensure_ascii=False), encoding='utf-8')
            env=dict(os.environ,CFSUB_DATA_DIR=str(stage),CFSUB_NO_PUBLISH='1')
            subprocess.run([EXPORT],env=env,check=True,stdout=subprocess.DEVNULL)
            output=json.loads((stage/'Germany-Direct.yaml').read_text())
            valid={p['name'] for p in output['proxies']}|{g['name'] for g in output['proxy-groups']}|{'DIRECT','REJECT'}
            if len({p['name'] for p in output['proxies']})!=len(output['proxies']):raise ValueError('Duplicate node names')
            if japan_endpoint:
                expected_japan = next(n for n in updated_extra if n['name'] == JP_NODE)
                if expected_japan not in output['proxies']:
                    raise ValueError(f'Generated subscription does not match {JP_NODE} configuration')
            for group in output['proxy-groups']:
                if any(name not in valid for name in group['proxies']):raise ValueError('Invalid group reference')
            assert output['rules']==template['rules']
            if args.dry_run:
                print('[cfsub] Dry run passed:',len(fixed),'fixed +',len(auto),'automatic; online subscription unchanged');return
            # All network/testing work finished before publication. Keep rollback copies.
            with (ROOT/'export.lock').open('w') as publication_lock:
                fcntl.flock(publication_lock,fcntl.LOCK_EX)
                if json.loads((ROOT/'routing-template.json').read_text())!=original_template or json.loads((ROOT/'cf-proxies.json').read_text())!=current or ((ROOT/'extra-proxies.json').read_bytes() if (ROOT/'extra-proxies.json').exists() else None)!=original_extra:
                    raise ValueError('Private configuration changed during update; retry')
                backup=ROOT/'update-backups'/time.strftime('%Y%m%d-%H%M%S');backup.mkdir(parents=True,mode=0o700)
                inputs = ['cf-proxies.json','routing-template.json']
                if japan_changed:
                    inputs.append('extra-proxies.json')
                files=inputs+['Germany-Direct.yaml','Germany-Direct-links.txt','Germany-Direct-sub.txt']
                for name in files:shutil.copy2(ROOT/name,backup/name)
                served=pathlib.Path('/srv/private-subscriptions')
                for name in ['clash.yaml','sub.txt']:shutil.copy2(served/name,backup/('served-'+name))
                try:
                    for name in inputs:
                        temporary=ROOT/(name+'.new');shutil.copy2(stage/name,temporary);temporary.replace(ROOT/name)
                    subprocess.run([EXPORT],env=dict(os.environ,CFSUB_LOCK_HELD='1'),check=True)
                except Exception:
                    for name in files:shutil.copy2(backup/name,ROOT/name)
                    for name in ['clash.yaml','sub.txt']:shutil.copy2(backup/('served-'+name),served/name)
                    raise ValueError('Publication failed; previous files restored')
                if not args.rules_only:cache.write_text(fixed_text)
            print('[cfsub] HTTPS subscription updated:',len(fixed),'fixed +',len(auto),'automatic. Credentials and running services unchanged.')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixed-only',action='store_true',help='Refresh fixed nodes while retaining current automatic nodes')
    parser.add_argument('--rules-only',action='store_true',help='Refresh full GitHub rules without changing any nodes or testing IPs')
    parser.add_argument('--fixed-file',help='Use a local fixed IP list instead of GitHub')
    parser.add_argument('--dry-run',action='store_true',help='Test and validate without changing the subscription')
    parser.add_argument('--candidates',type=int,default=80)
    parser.add_argument('--keep-top',type=int,default=5)
    args=parser.parse_args()
    try:
        if not 1<=args.keep_top<=24 or not args.keep_top<=args.candidates<=160:raise ValueError('Use 1..24 selected IPs and up to 160 candidates')
        run(args)
    except Exception as exc:
        print('[cfsub] ERROR:',str(exc) if isinstance(exc,ValueError) else type(exc).__name__,flush=True)
        raise SystemExit(1)
