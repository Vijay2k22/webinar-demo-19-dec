"""Manual release stages. Each step receives its inputs from GitHub Actions."""
import ast, base64, hashlib, html, json, os, sys, re, time, urllib.request
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import boto3

e = os.environ
stage, target = sys.argv[1], e['TARGET']
if target not in ('Dev', 'Prod') or e['DEV'] == e['PROD']:
    sys.exit('Choose Dev or Prod and provide two distinct IDs')
instance, bucket = e[target.upper()], e['BUCKET']
sha, run = e['GITHUB_SHA'], e['GITHUB_RUN_ID']+'-'+e['GITHUB_RUN_ATTEMPT']
prefix = 'artifacts/'+sha+'/'
s3, ssm = boto3.client('s3'), boto3.client('ssm')
page = Path('page.html')

# Inspect literal values without executing the submitted Python file.
def settings():
    nodes = ast.parse(Path('app/app.py').read_text()).body
    return {n.targets[0].id: ast.literal_eval(n.value) for n in nodes
            if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name)}

if stage == 'check':
    # Confirm that the student's Name tag, instance ID and online agent agree.
    server = boto3.client('ec2').describe_instances(InstanceIds=[instance])['Reservations'][0]['Instances'][0]
    tags = {t['Key']: t['Value'] for t in server.get('Tags',[])}
    if server['State']['Name'] != 'running' or tags.get('Name') != target:
        sys.exit('Check instance state and Name tag for '+target)
    nodes = ssm.describe_instance_information(Filters=[dict(Key='InstanceIds',Values=[instance])])
    if not any(n['PingStatus']=='Online' for n in nodes['InstanceInformationList']):
        sys.exit('SSM is offline')
    s3.head_bucket(Bucket=bucket)
    boto3.client('logs').describe_log_streams(logGroupName=e['GROUP'],limit=1)
    boto3.client('sns').get_topic_attributes(TopicArn=e['TOPIC'])
    Path('url').write_text('http://'+server['PublicIpAddress']+'/')

elif stage == 'mapping':
    if settings().get('ENVIRONMENT') not in ('Dev','Prod'):
        Path('failure').write_text('ENVIRONMENT_MISMATCH')
        sys.exit('Expected ENVIRONMENT = "Dev" or "Prod"')

elif stage == 'package':
    # Prod must use the exact package that passed the public Dev check.
    data = settings()
    if not re.fullmatch(r'v\d+\.\d+(?:\.\d+)?',data['VERSION']):
        sys.exit('Use a version such as v1.0')
    raw = json.dumps(data,sort_keys=True).encode()
    checksum = hashlib.sha256(raw).hexdigest()
    Path('digest').write_text(checksum)
    if target == 'Dev':
        s3.put_object(Bucket=bucket,Key=prefix+'release.json',Body=raw)
    else:
        def get(key):
            return s3.get_object(Bucket=bucket,Key=prefix+key)['Body'].read()
        tested = get('release.json')
        if tested != raw or get('dev-verified.sha256').decode() != checksum:
            sys.exit('Deploy this commit to Dev first')
        data = json.loads(tested)
    # Insert only display values. The selected target controls the actual server.
    values = dict(ENV='Development' if target=='Dev' else 'Production',HOST='6f-web-'+target.lower(),
                  DATE=datetime.now(ZoneInfo('Asia/Kolkata')).strftime('%d %b %Y, %I:%M %p'),
                  VERSION=data['VERSION'],COLOR='#008561' if target=='Dev' else '#b45309',
                  TITLE=html.escape(data['APP_TITLE']).replace(' Webinar','<br>Webinar'),
                  PRESENTER=html.escape(data['PRESENTER']),ORG=html.escape(data['ORGANIZATION']))
    text = data['HTML']
    for key,value in values.items():
        text = text.replace('@@'+key+'@@',value)
    page.write_text(text+'\n<!-- '+sha+' '+run+' -->\n')

elif stage == 'deploy':
    # Replace the page atomically. SSM receives HTML, never executable app code.
    encoded = base64.b64encode(page.read_bytes()).decode()
    command = f"""set -eu
cd /usr/share/nginx/html
file=$(mktemp .page.XXXXXX)
echo '{encoded}' | base64 -d > "$file"
chmod 644 "$file"
mv -f "$file" index.html
if command -v restorecon >/dev/null; then restorecon index.html; fi
systemctl is-active nginx"""
    result = ssm.send_command(InstanceIds=[instance],DocumentName='AWS-RunShellScript',Parameters={'commands':[command]})
    cid = result['Command']['CommandId']
    print('SSM command',cid)
    ssm.get_waiter('command_executed').wait(CommandId=cid,InstanceId=instance)

elif stage == 'verify':
    # Compare the whole page, including the unique run marker.
    with urllib.request.urlopen(Path('url').read_text(),timeout=20) as response:
        if response.read()!=page.read_bytes():
            sys.exit('Deployed page differs from the expected release')
    if target=='Dev':
        s3.put_object(Bucket=bucket,Key=prefix+'dev-verified.sha256',Body=Path('digest').read_bytes())
    print('Verified',Path('url').read_text())

elif stage == 'report':
    # Send results to all three destinations even if one is unavailable.
    steps = {k:v['outcome'] for k,v in json.loads(e['STEPS']).items()}
    reason = Path('failure').read_text() if Path('failure').exists() else ', '.join(k for k,v in steps.items() if v=='failure')
    url = Path('url').read_text() if Path('url').exists() else ''
    body = json.dumps(dict(environment=target,instance=instance,commit=sha,run=run,result=e['RESULT'],reason=reason,url=url,steps=steps))
    subject = '6F | '+target+' deployment | '+e['RESULT']
    message = subject+'\n'+reason+'\n'+url+'\nhttps://github.com/'+e['GITHUB_REPOSITORY']+'/actions/runs/'+e['GITHUB_RUN_ID']
    with open(e['GITHUB_STEP_SUMMARY'],'a') as f:
        print(message,file=f)
    def log():
        logs = boto3.client('logs')
        args = dict(logGroupName=e['GROUP'],logStreamName='deployment-'+target.lower()+'-'+run)
        logs.create_log_stream(**args)
        logs.put_log_events(**args,logEvents=[dict(timestamp=int(time.time()*1000),message=body)])
    errors = []
    for task in [lambda:s3.put_object(Bucket=bucket,Key=f'deployments/{target.lower()}/{run}/report.json',Body=body.encode()),
                 log,lambda:boto3.client('sns').publish(TopicArn=e['TOPIC'],Subject=subject,Message=message)]:
        try: task()
        except Exception as err: errors.append(str(err))
    if errors: sys.exit(str(errors))
