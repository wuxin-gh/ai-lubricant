import re
path = r"C:\Users\Administrator\AppData\Roaming\npm\node_modules\@tencent-ai\codebuddy-code\dist\codebuddy-headless.js"
line = open(path, encoding='utf-8').readlines()[2241] if False else open(path, encoding='utf-8').readlines()[2251]
# Print contexts around likely UA literals and around USER_AGENT constants near module 24618.
for target in ['GitHubCopilotChat/0.35.0', 'KimiCLI/1.5', 'CodeBuddy/g', 'codebuddy/g', 'User-Agent']:
    print('====', target)
    for m in re.finditer(re.escape(target), line):
        s=max(0,m.start()-600); e=min(len(line),m.end()+800)
        print(line[s:e])
        print('----')
