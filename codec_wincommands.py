"""Which cmd.exe and PowerShell commands are dangerous (docs/WINDOWS-PORT-DESIGN.md, section 6).

codec_config.is_dangerous asks `dangerous()` on Windows, after its own checks. The answer is the reason in a few plain
words, or "". Like the Mac check it catches a slip or a model's habit, so that somebody is asked first. It is not the
boundary: a check on text can always be walked past.

The text is cut into commands the way cmd.exe and the way PowerShell cut it: a separator counts when one of the two
takes it for one. What hides a name comes off (^ and ` escapes, quotes inside a word, folders, endings), and the name
each command starts with is looked up in the tables. Secret files, .NET calls and names put together from pieces are
looked for in the whole text. Text only and standard library only, so the Mac's tests run it too.
"""
from __future__ import annotations

import re
import unicodedata

from codec_envscrub import SECRET_NAME_RE
from codec_winpaths import RUNS_WHEN_OPENED

_LONGEST = 200_000      # characters; a Windows command line ends at 32,767
_MANY = 100             # names looked up in one command that runs others
_STEPS = 100_000        # words looked at in one text, with everything it nests

_HIDES = "hides the name of what it runs"
_TANGLED = "is too long or too tangled to check"
_FEEDS = "runs what another program feeds it"
_ROUNDABOUT = "runs code in a roundabout way"
_ELSEWHERE = "runs something as another user or on another computer"
_SENDS = "sends data to another computer"
_LASTING = "changes the registry or a lasting setting"
_SERVICE = "changes a service or what starts by itself"
_RIGHTS = "changes an account or who may open files"
_DISK = "changes a disk or how Windows starts"
_ENDS = "ends programs, services or the session"
_PROTECTION = "changes the network or how Windows protects itself"
_IN_WINDOWS = "writes into a folder of Windows or of a program"


def _table(rows: dict) -> dict:
    """{"a b": x} as {"a": x, "b": x}"""
    return {name: value for names, value in rows.items() for name in names.split()}


def _patterns(*rows: tuple) -> list:
    return [(re.compile(pattern, re.I), reason) for pattern, reason in rows]


# ── dangerous whatever follows the name ──
_ALWAYS = _table({
    "del erase rd rmdir deltree rm ri clc sdelete sdelete64 dd shred unlink srm rimraf del-cli cleanmgr":
        "deletes files",
    "diskpart bcdedit bcdboot bootrec bootsect bootcfg vssadmin wbadmin diskshadow fsutil reagentc mountvol subst "
    "chkdsk dism sfc defrag manage-bde format-volume ndr systemreset sysprep": _DISK,
    "regedit regedt32 regini rp clp stz setx powercfg pnputil wusa slmgr": _LASTING,
    "schtasks sasv spsv nssm": _SERVICE,
    "takeown icacls cacls xcacls gpupdate secedit dsadd dsmod dsrm": _RIGHTS,
    "netsh auditpol mpcmdrun": _PROTECTION,
    "taskkill tskill pskill spps kill kill-port fkill shutdown psshutdown logoff tsdiscon tscon rwinsta iisreset":
        _ENDS,
    "iex invoke-expression add-type mshta rundll32 regsvr32 regsvcs regasm wscript cscript msiexec installutil msbuild "
    "hh cmstp odbcconf pcalua iwmi swmi rwmi icim ncim scim rcim": _ROUNDABOUT,
    "runas sudo gsudo psexec psexec64 winrs etsn nsn cnsn ipsn": _ELSEWHERE,
    "cmdkey vaultcmd get-credential convertfrom-securestring export-pfxcertificate ntdsutil esentutl procdump "
    "procdump64 mimikatz": "reads saved passwords or locked files",
    "scp sftp ftp tftp pscp psftp plink telnet socat rsync rclone send-mailmessage start-bitstransfer bitsadmin "
    "certreq": _SENDS,
    "mklink": "makes a link to another file",
    "printenv": "shows every setting, keys as well",
})

# ── but not when they only show something ──
_SHOWS = {name: re.compile(pattern) for name, pattern in {
    "netsh": r"(?!.*\bkey\b)(?:\s(?!(?:add|delete|dump|exec|import|install|reset|set)\b)[a-z][\w-]*){0,3}\sshow\b",
    "schtasks": r"\s/query\b",
    "powercfg": r"(?!.*/output)\s[-/](?:l|list|a|q|query|batteryreport|getactivescheme|lastwake|requests)\b",
    "vssadmin": r"\slist\b",
    "fsutil": r"\s(?:fsinfo|volume diskfree)\b",
    "bcdedit": r"(?:\s/enum\b.*)?\s*$",
    "icacls": r"\s[^\s/]+\s*$",
    "sfc": r"\s/verifyonly\b",
    "dism": r"(?!.*\s/(?!get-|online\b|image:|english\b|format:))(?=.*\s/get-)",
}.items()}

# ── PowerShell: every command that starts with one of these verbs, but for the harmless ones ──
_VERBS = {
    "remove": "deletes something", "clear": "empties something", "uninstall": "removes a program",
    "unregister": _SERVICE, "register": _SERVICE, "stop": _ENDS, "restart": _ENDS, "suspend": _ENDS,
    "disable": "switches something off", "enable": _PROTECTION, "reset": "resets something",
    "initialize": _DISK, "dismount": _DISK, "grant": _RIGHTS, "revoke": _RIGHTS, "block": _RIGHTS, "unblock": _RIGHTS,
}
_HARMLESS = frozenset(
    "clear-host clear-variable clear-history remove-variable remove-module remove-job remove-event remove-typedata "
    "remove-psbreakpoint register-argumentcompleter unregister-event stop-job stop-transcript stop-loss clear-cut"
    .split())
# ── and the ones that set up Windows itself:  New-LocalUser  Set-MpPreference  Add-VpnConnection ──
_SETS_UP = re.compile(
    r"(?:set|new|add|start|resume|rename|update|import|install|invoke|mount|connect|enter|restore|repair|resize"
    r"|optimize|lock|unlock|move|copy)-(?:acl$|ad(?:user|group|object|computer|account|domain|service|organi)|appx"
    r"|bitlocker|cim|(?:pfx)?certificate|computer|date$|disk|dns|dsc|executionpolicy|gp(?:o|link|update|perm|regi)"
    r"|local(?:user|group)|mppreference|net(?:adapter|connection|firewall|ip|nat|neighbor|route|tcp|udp)|partition"
    r"|processmitigation|psdrive|psrepository|pssession|scheduled|service$|smb|storage|timezone|vhd|virtualdisk|vm"
    r"|volume|vpn|windows(?!ize|tate|tyle)|wmi|wsman)")

# ── dangerous with these arguments. They are matched without quotes and escapes, after one space. ──
_DRIVE = r"\s[a-z]:(?!\\\w)|\s/\w|[%$!][a-z{_]"
_GIVEN = (r"^(?:\s[-/]\S+(?:\s\w+)?)*\s*(?:@\s*)?\($", _HIDES)  # powershell -c ('r'+'m a')   cmd @('/c','rd a')
_FLAGS = "[#0-46aBfgGiIjJklLMnNOpqRsSvVZ]*"                 # curl's switches without a value:  -sSX POST
_POSTS = (r"\s(?:(?-i:-" + _FLAGS + r"X)|--request[\s=]|--method[\s=]|-(?:me|cu|cm)\w*[\s:])"
          r"(?!\s*(?:get|head|options)\b)|\s-(?:bo\w*|infi\w*|form?)(?![\w-])|\s@[a-z_]\w*(?:\s|$)", _SENDS)
_RULES = {name: _patterns(*rows) for name, rows in _table({
    "reg": [(r"^\s(?!query\b|compare\b|$)", "changes or copies the registry")],
    "sc": [(r"^\s(?:\\\\\S+\s)?(?:start|stop|pause|continue|control|config|failure\w*|sidtype|privs|managedaccount"
            r"|create|delete|sdset|triggerinfo|preferrednode|boot|lock|[%$!]\S+)(?!\S)", _SERVICE)],
    "format": [(_DRIVE, "erases a disk")],
    "convert": [(_DRIVE, _DISK)],
    "recover": [(r"\s\S*[:\\]", _DISK)],
    "cipher": [(r"\s/[a-z]", "wipes or locks files")],
    "robocopy": [(r"\s/(?:mir|purge|move?|job)\b", "deletes files while it copies")],
    "attrib": [(r"\s[+-]\w*[sh]", "hides files or opens system files")],
    "move mv mi move-item": [(r"\snul\b", "deletes files")],
    "net net1": [(r"\s(?:users?|(?:local)?groups?|accounts|share|use|sess\w*|files?|computer|start|stop|pause|continue)"
                  r"(?![\w-])", "changes accounts, shares or services")],
    "winrm": [(r"\s(?:quickconfig|qc|set|create|delete|invoke)\b", _PROTECTION)],
    "certutil": [(r"\s[-/](?!hashfile\b|dump\b|v\b)\w", "fetches, unpacks or trusts a file")],
    "wmic": [(r"\b(?:call|delete|create|set|assoc)\b|/(?:node|record|output|append)|/format:(?!list|csv|table|value)"
              r"|^(?!.*\s(?:get|list)\b).*\swhere\s", "runs or changes something through WMI")],
    "wevtutil": [(r"\s(?:cl|sl|im|um|epl|clear-log|set-log|install-manifest|uninstall-manifest|export-log)\b",
                  "empties or changes the event log")],
    "assoc ftype": [(r"=", "changes which program opens a file")],
    "route": [(r"^(?:\s-[46p])*\s(?:-f|add|delete|change)\b", _PROTECTION)],
    "winget choco scoop": [(r"\s(?:uninstall|remove|rm|reset)\b", "removes a program")],
    "control": [(r"\.cpl\b", _ROUNDABOUT)],
    "finger": [(r"@", _SENDS)],
    "nc ncat netcat": [(r"\s-\w|\s\S+\s\d{1,5}(?!\S)", _SENDS)],
    "ssh": [(r"proxycommand|localcommand", _ROUNDABOUT), (r"<", _SENDS)],
    "git": [(r"\balias\.[^\s=]{1,80}[\s=]!", _ROUNDABOUT)],
    "reset": [(r"^\ssession\b", _ENDS)],
    "truncate": [(r"\s-s|\s--size", "empties files")],
    "new-item ni": [(r"\s(?:symboliclink|junction|hardlink)\b", "makes a link to another file")],
    "new-object": [(r"^\s(?!(?:-t\w*[\s:])?(?:system\.)?(?:pscustomobject|psobject|object|random|datetime|timespan"
                    r"|version|guid|uri|(?:collections|text|globalization)\.[\w.,\[\]]+)(?:\s(?!-c)|$))",
                    "uses .NET or a COM object directly")],
    "set": [(r"^\s*(?:[<>]|$)"
             r"|^\s(?!(?:PATH\w*|TE?MP|USER\w*|COMPUTERNAME|OS|PROMPT)\s*$)(?-i:[A-Z][A-Z\d_]+)\s*(?:[<>]|$)"
             r"|^\s(?=\w+$)\w*?" + SECRET_NAME_RE.pattern.replace("(?i)", ""), "shows settings, keys as well")],
    "wsl": [(r"\s(?:-t\b|--(?:unregister|shutdown|terminate|uninstall|import|mount|install))",
             "deletes or stops a Linux system")],
    "start-process saps": [(_GIVEN[0].replace(r"(?:@\s*)?", ""), _HIDES)],
    "powershell pwsh": [
        _GIVEN,
        (r"\s[-/]{1,2}e(?:c|n(?:c\w*)?)?(?!\w)", "runs code that is written so that nobody can read it"),
        (r"\s[-/]{1,2}(?:ep|ex\w*)[\s:]+(?!restricted|allsigned|remotesigned|default)",
         "switches off PowerShell's check on scripts"),
        (r"\s[-/]{1,2}w(?:i\w*)?[\s:]+(?:h|1)", "runs where nobody sees it"),
        (r"\s-(?!\S)|<", _FEEDS)],
    "cmd": [_GIVEN, (r"<", _FEEDS)],
    "curl": [_POSTS, (r"\s(?-i:-(?!(?i:timeout))" + _FLAGS + r"[dFTK])|\s(?:-H\s?|--header[\s=])@"
                      r"|\s--(?:da|fo|up|js|url-q|conf|mail-)", _SENDS)],
    "wget": [_POSTS, (r"\s--(?:post|body)-", _SENDS)],
    "iwr irm invoke-webrequest invoke-restmethod": [_POSTS, (r"\s-b(?!\w)", _SENDS)],
}).items()}

# ── programs that take a program as text, and the switch it comes with ──
_INLINE = {name: re.compile(switch) for name, switch in _table({
    "python pythonw py pypy": r"-[bdeiopqsuv]*c.*",
    "node nodejs bun deno": r"-(?:p|p?e.*)|--(?:eval|print)\S*|eval",
    "perl ruby rubyw lua luajit rscript": r"-[\dailnpstw]*e.*",
    "php": r"-r.*",
    "bash sh zsh": r"-[a-z]*c",
}).items()}
_TAKES_VALUE = frozenset(("-x", "-w", "-r", "-d", "-i", "--require", "--import", "--loader"))

# ── commands that run the command in their arguments: any word can be it, or only the first one that is no switch ──
_RUNS_OTHERS = _table({
    "cmd powershell pwsh powershell_ise conhost wt wsl ssh forfiles busybox saps start-process icm invoke-command "
    "start-job sajb start-threadjob sal set-alias nal new-alias doskey cross-env env": "any",
    "start call ii invoke-item explorer import-module ipmo npx bunx uvx shx xargs nohup time": "first",
})
_NESTS = re.compile(r"\b(?:" + "|".join(name for name, which in _RUNS_OTHERS.items() if which == "any") + r")\b")
_WITH_VALUE = ("/d", "/node", "/affinity", "/machine")      # switches of start
# After these comes the command itself, and its switches are its own:  powershell -c "xcopy a b /e"
_ITS_COMMAND = _table({
    "cmd": re.compile(r"(\s/c)(?!\s?\().*", re.I | re.S),
    "powershell pwsh": re.compile(
        r"(\s[-/]{1,2}(?:c(?:om?m?a?n?d?(?:withargs)?|wa)?|f(?:il?e?)?)\s)(?!-\s?(?:<|$)|\().*", re.I | re.S),
})
# A switch that takes a value, so the word after it is not the program:  -ArgumentList $x
_VALUE_NEXT = re.compile(r"[-/]{1,2}(?:a|d|m|n(?!o)|o|p|i$|l$|u|w(?!ait)|red|cr|ep|ex|inp|ver)")
# $x = 5   $x.Count   $env:PATH   $x | y   [math]::PI: a value and no call
_VALUE = re.compile(r"\[|\$(?:[*\d]|\w+\s?[.\[:|=+*%?!]|(?:psversiontable|pshome|host|pid|profile)\b)", re.I)
# Names that only cmd or PowerShell know: never a file, so C:\x\del is a folder with that name.
_NO_FILE = frozenset(
    "del erase rd ri clc rp clp spps spsv sasv iex ndr etsn nsn iwmi rwmi swmi icim start saps icm sal nal ii sajb set"
    .split())

# ── writing: harmless in the user's folders, not in these places ──
_WRITES = frozenset(
    "copy xcopy robocopy move ren rename cp cpi mv mi ni si sp sc ac tee rni rnp cpp mp md mkdir replace expand tar 7z "
    "attrib cli export-csv epcsv copy-item move-item rename-item new-item set-item set-itemproperty new-itemproperty "
    "rename-itemproperty copy-itemproperty move-itemproperty set-content add-content out-file tee-object "
    "expand-archive curl wget iwr irm invoke-webrequest invoke-restmethod".split())
_SYSTEM = (r"(?:(?:(?<=[\s=,>(])|(?<=\bcd)|(?<=chdir))(?:[a-z]:|%\w+%|\$env:\w+)?[\\/]+"
           r"(?:windows|winnt|program files|programdata|progra~\d|boot|efi|recovery)(?=[\\/\s]|$)"
           r"|\.\.[\\/]+(?:windows|program files|programdata)\b"
           r"|%(?:windir|systemroot|programfiles|programw6432|programdata|allusersprofile|commonprogramfiles)[^%\s]*%"
           r"|\$\{?env:(?:windir|systemroot|program|allusers|commonprogram)|system32|syswow64|[\\/]start menu"
           r"|programs[\\/]startup|(?:shell:(?:common )?|getfolderpath\s?\(\s?(?:common)?)(?:startup|system|programs)"
           r"|\$profile\b|\$pshome\b)")
_UNPACKED = (".exe", ".bat", ".cmd", ".ps1", ".msi")
_HOME = (r"(?:~|%userprofile%|%homepath%|\$\{?home\}?|\$\{?env:(?:userprofile|homepath)\}?"
         r"|[a-z]:[\\/]+users[\\/]+[^\\/\s]+)")
_TARGETS = _patterns(
    (_SYSTEM, _IN_WINDOWS),
    (r"\bhk(?:lm|cu|cr|u|cc):|registry::", _LASTING),
    (r"\b(?:alias|function):", _HIDES),
)
_BY_PATH = re.compile(                                      # called by its full path, which is no target then
    r"(^|[&|;({]|\b(?:do|else|call|start(?:\s/\w+){0,9}|cmd(?:\.exe)?(?:\s/\w){1,9}|exist(?:\s\S+)?|test-path|get-filehash)\s)\s?"
    r"[^\s&|;(){}]*[\\/](?:system32|syswow64)[\\/][\w-]+(?:\.exe)?(?!\S)")
_COPIED = re.compile(r"\b(copy|xcopy|cp|copy-item)((?:\s/\w+)*)\s(?![-/])[^\s&|;]+(?=\s(?![-/])[^\s&|;])")
_ENTERS = re.compile(r"\b(?:cd|chdir|pushd|sl|(?:set|push)-location)\s?(?:/d\s|-\w+\s)?" + _SYSTEM)

# ── looked for in the whole text, in lower case, without quotes and escapes ──
_ANYWHERE = _patterns(
    # keys, saved sign-ins, CODEC's own folder
    (r"(?<![\w-])\.(?:ssh|aws|codec|gnupg|azure|kube|git-credentials|netrc|npmrc|pypirc|docker[\\/]+config\.json)(?![\w-])"
     r"|[\\/]huggingface[\\/]+token\b|[\\/]\.claude[\\/]+\.credentials|\bgetnetworkcredential\b"
     r"|\b(?:type|cat|gc|get-content|more|findstr|sls|select-string)\s[^|;&]{0,200}(?<![\w-])\.env"
     r"(?!\.(?:example|sample|template))(?![\w-])"
     r"|\bgh auth token\b|\bprint-access-token\b|\bget-access-token\b|\bgit credential fill\b"
     r"|\bid_(?:rsa|dsa|ecdsa|ed25519|\w{0,6}[*?\[])|[\\/](?:github cli|\.config[\\/]+gh|gcloud|_netrc)\b",
     "reads or changes keys or saved sign-ins"),
    (r"[\\/*](?:login data|web data|local state|user data|network[\\/]cookies|firefox[\\/]+profiles)\b"
     r"|\bkey[34]\.db|\blogins\.json|\bcookies\.sqlite|appdata[^|&;<>]{0,200}[\\/](?:inet)?cookies\b"
     r"|[\\/]microsoft[\\/]+(?:credentials|protect|vault)\b|consolehost_history|historysavepath",
     "reads saved passwords or browser data"),
    (r"[\\/]config[\\/]+(?:sam|security|system|regback)\b|\bhklm:?[\\/]+(?:sam|security)\b|\bntds\b",
     "reads the passwords of this computer"),
    (r"\b(?:invoke-command|icm)\s(?:[^|;]{0,300}\s)?-(?:cn|comp|ho|se|vm)\w*", _ELSEWHERE),
    # a folder with a hidden name: .s?h   ~\.$x
    (_HOME + r"[\\/]+[^\\/\s]{0,80}[*?\[][^\\/\s]{0,80}[\\/]|" + _HOME + r"[\\/]+\.[^\\/\s]{0,80}[*?\[$%]"
     r"|(?<![\w.-])\.(?:\w{1,80}[*?\[]|[?\[])[^\\/\s]{0,80}[\\/]|(?<![\w.*?\]-])\.(?:ss?|aw?|co?d?e?|gn\w?)[*?\[]",
     "hides which folder it means"),
    # \\server\share, \\.\PhysicalDrive0
    (r"(?<![:\w.\\/-])[\\/]{2}[\w.?$][\w.$-]*(?:@\w+){0,2}[\\/]|(?<=\w\w:)\\\\[\w.?$][\w.$-]*\\"
     r"|\bfile:[\\/]{2}[\w.$-]+[\\/]", "opens another computer or a device"),
    (r">\s?(?:[^\s<>|&]{0,200}?" + _SYSTEM + r"|" + _HOME + r"[\\/])", "writes over a file outside the project"),
    # dir env:  gci -Path env:*
    (r"\b(?:dir|ls|gci|gi|gc|cat|type|cd|sl|pushd|get-\w+|(?:set|push)-location)\s(?:-\w+\s){0,4}[\w.\\]{0,60}"
     r"(?:env:|environment::)[\\/]?(?:$|[^\w\\/]|\w*[*?\[])", "shows every setting, keys as well"),
    # (Get-Service x).Stop()
    (r"\b(?:get-service|gsv)\b[^|;]{0,300}\)\s?\.\s?(?:stop|pause|start|continue)\s?\(", _SERVICE),
    (r"\bpsexecutionpolicypreference\b", "switches off PowerShell's check on scripts"),
    # copy /y nul a.txt   $null > a.txt   Set-Content a.txt -Value $null
    (r"\b(?:copy|xcopy)(?:\s/\w+)*\snul\s[^\s&|<>]|\$null\s?>\s?[^\s>&$]"
     r"|\b(?:set-content|sc)\s[^|;&]{0,300}-v\w*[\s:]\s?\$null\b", "empties files"),
    # gci x | % Delete   (gci x).ForEach('Delete')   gci x | % $m
    (r"(?:%|\bforeach|\bforeach-object)\s?\(?\s?(?:-m\w*[\s:]\s?)?"
     r"(?:delete|kill|terminate|moveto|stop|encrypt)\b(?!\s?=)", "deletes or ends something through .NET"),
    (r"\|\s?(?:%|foreach(?:-object)?)\s(?:-m\w*[\s:]\s?)?\$\w+\s*(?:$|[|;)}])|\.foreach\s?\(\s?\$\w+\s?\)"
     r"|\$\{?(?:alias|function):", _HIDES),
    # iwr "http://x/?d=$(gc a.txt)"   nslookup "$(gc a.txt).x"
    (r"(?:https?://|\b(?:nslookup|resolve-dnsname|ping|tracert|test-(?:net)?connection|tnc)\s)\S{0,300}?"
     r"\$\(\s?(?:gc|cat|type|get-content|get-clipboard|\[(?:system\.)?io\.)", _SENDS),
)
# %NAME%  !NAME!  $env:NAME  env:NAME, read and not set
_VARIABLE = re.compile(r"%([a-z_][^%\s:]{0,80})(?::[^%\n]{0,80})?%|!([a-z_]\w{0,80})!"
                       r"|(?<![\w\]])env:[\\/]?([a-z_]\w{0,80})\}?(?!\w|\s?=[^=])")

# ── looked for with the quotes still there: a text taken apart or put together ──
_PIECES = re.compile(
    r"[\"']\s?\)?\s?-join\b|(?:^|[(=&{;|,\n])\s?-join\b"
    r"|\{\d[^{}\"'\n]{0,40}\}[^\"'\n]{0,40}[\"']\s?\)?\s?-f\s?\(?\s?[\"']"
    r"|[\"']\s?\.\s?(?:replace|substring|insert|remove|split|tochararray)\s?\(|[\"']\s?\[\s?-?\d"
    r"|\$[\w:]+\s?\[[\d,.\s-]+\]\s?(?:\+|-join)|\[(?:system\.)?string\]\s?::\s?(?:join|concat|format)"
    r"|\$\(\s?[\"'][^\"'\n]{0,80}[\"']\s?\)", re.I)

# ── .NET and PowerShell's own insides, looked for outside quotes; `(` ends a piece that was cut there ──
_NET_HARMLESS = (
    r"(?:system\.)?(?:math|datetime|datetimeoffset|timespan|timezoneinfo|guid|string|u?int\d*|long|double|decimal"
    r"|float|byte|char|bool|version|uri|enum|array|console|consolecolor|bitconverter|regex|environment|io\.path"
    r"|(?:text|collections|globalization)\.[\w.]+(?:\[[\w.,\s]*\])?|linq\.enumerable|net\.servicepointmanager"
    r"|net\.securityprotocoltype|runtime\.interopservices\.runtimeinformation|diagnostics\.stopwatch"
    r"|web\.httputility|net\.webutility)\s?\]"
    r"|(?:system\.)?io\.(?:file|directory)\s?\]\s?::\s?(?:exists|read|get|enumerate)"
    r"|(?:system\.)?convert\s?\]\s?::\s?to(?!char)")
_CODE = re.compile(
    r"\[\s?(?!" + _NET_HARMLESS + r")[a-z_][\w.,=+\s-]*(?:\[[^\[\]]*\]\s?)?\]\s?::|^[)}]\s?::"
    r"|\[(?:system\.)?environment\s?\]\s?::\s?(?!newline|machinename|username|osversion|processorcount|is64|tickcount"
    r"|currentdirectory|getfolderpath|version)"
    r"|\[(?:[\w.]*\.)?(?:powershell|wmiclass|wmi|wmisearcher|adsi|adsisearcher|type)\]"
    r"|\[char(?:\[\])?\]\s?[^:\s\])]|\$\w+\s?::|\$executioncontext|\bamsi\w+|frombase64string"
    r"|\.(?:assembly|get(?:methods?|fields?|types|constructors?|members?)|invoke\w*)\b"
    r"|\.(?:newscriptblock|addscript|kill|terminate|moveto|closemainwindow|delete\w*|setvalue|setaccesscontrol"
    r"|setpassword|(?:up|down)load(?:string|file|data|values)\w*|(?:post|put|send)async|win32shutdown|reboot|shutdown"
    r"|uninstall|stopservice)\s?\(|(?:^\)|\$\w+)\.create\w*\s?\(|(?:^[)}]?|\$[^\s$]{0,80})\.\s?(?:\$\w+\s?)?\($", re.I)

_PREFIX = re.compile(                                       # what may stand in front of a command
    r"[\s@,;=({]+|\d?[<>]{1,2}\s?(?:\"[^\"]*\"|[^\s\"])+"     # cmd skips these; a redirection
    r"|(?:do|else|return)(?=[\s@,;=])"
    r"|if(?:\s|(?=/))(?:/i\s)?(?:not\s)?(?:(?:exist|defined|errorlevel|cmdextversion)\s(?:\"[^\"]*\"|[^\s\"])+"
    r"|(?:\"[^\"]*\"|[^\s\"])+\s?(?:==|(?:equ|neq|lss|leq|gtr|geq)\s)\s?(?:\"[^\"]*\"|[^\s\"])+)", re.I)
_ASSIGNED = re.compile(r"(?:\s?(?:,\s?)?\$[^\s=,$]+)*\s?[-+*/%?.]{0,2}=(?!=)")       # $x = command
_LEAD = re.compile(r"(?:\"[^\"]*\"|'[^']*'|[^\s\"'])+")
_ANY_WORD = re.compile(r"[^\s,;=(){}&|]+")
_REST = re.compile(r"[^&|;\n]*")
_OWN = re.compile(r"(del|erase|rd|rmdir|copy|move)(?=[\\:+\[\]]|\.(?:$|[\\/.]))")
_ENDING = re.compile(r"\.(?:exe|com|bat|cmd)(?=$|[\s/\\,;=<>:.])")
_FOLDER = re.compile(
    r"%(?:cd|temp|tmp|userprofile|home\w+|public|onedrive|(?:local)?appdata|program\w+|system\w+|windir)%"
    r"|\$\{?(?:home|pwd|psscriptroot|env:(?:temp|tmp|userprofile|public|onedrive|(?:local)?appdata))\}?")
_SHORT_NAME = re.compile(r"(?:^|[\\/\s\"'=:])(?<!\\users\\)(?!progra~)(?=[^~]{0,7}[a-z_])[^\\/\s\"'@=:<>|*?~]{1,8}"
                         r"~\d{1,4}(?=[\\/.\s\"']|$)", re.I)
_OPENS = tuple(end for end in RUNS_WHEN_OPENED
               if end not in (".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".psd1", ".msc"))
_SPECIAL = re.compile(r"[\"'`^&|;(){}#\n]")
_CUTS = ("", ";", "|", "||", "&&", "(", "{", "\n")          # after one of these a lone & calls, it does not separate
_SETS = re.compile(r"[\s@]*set\s", re.I)                     # set "x=& del a": echo %x% runs it
# cmd opens a block with ( only at the start of a command and after these. An empty match: not there.
_BLOCK = re.compile(r"[\s@]*(?:(?:[^(\n]{0,200}?/[ckr]\s?\"?)?(?:if|for|else|do)\b)?", re.I)
_CONDITION = re.compile(r"((?:\bexist|==|\bif(?:\s/i)?(?:\snot)?)\s?)\"[^\"\n]*\"", re.I)
_CALLS = re.compile(r"& ?\( ?(?:[\"'$\[]|g(?:cm|al|et-))", re.I)      # &('de'+'l') a   &(gcm r*-i*) a
_HELP = ("/?", "-?")
_ESCAPES = str.maketrans("", "", "^`")
_LOOKALIKES = {**dict.fromkeys((*range(0x2010, 0x2016), 0x2212), "-"),
               **dict.fromkeys(range(0x201C, 0x2020), '"'), **dict.fromkeys(range(0x2018, 0x201C), "'")}


def _plain(text: str) -> str:
    """One space for any gap, a plain character for one that looks or works like it, nothing for what is invisible."""
    text = re.sub(r"(?i)`u\{0*(2d|3\d|[46][1-9a-f]|[57][\da])\}",                                # `u{72}eg
                  lambda code: chr(int(code.group(1), 16)), text)
    if not text.isascii():
        text = unicodedata.normalize("NFKC", text).translate(_LOOKALIKES)       # a character can become eighteen
        text = "".join(c for c in text[:_LONGEST + 1] if unicodedata.category(c) != "Cf")
    text = re.sub(r"(?i)(?<![\w\"\\/])(del|erase|rd|rmdir|start|call|copy|move|ren)(?=\"|\\\\)", r"\1 ", text)  # del"a"
    text = re.sub(r"(?i)\b(?:(?:uv|poetry|pdm|pipenv|hatch|pixi|(?:micro)?mamba|conda|pipx)\srun|(?:pnpm|yarn)\sdlx"
                  r"|(?:p?npm|yarn)\sexec|bun\sx)\b", "npx", text)                # they run what follows, as npx does
    text = re.sub(r"\r\n?|[\x85\u2028\u2029]|#>", "\n", text)
    text = re.sub(r"<(?=#)|[\d*]?(?:[<>]&\d|>{1,2}\s?(?:\$null|nul)(?![\w.\\/-]))|[^\S\n]+", " ", text, flags=re.I)
    text = re.sub(r"(\$\{?[\w:]+\}?)=(?!=)", r"\1 = ", text)
    return re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", "", re.sub(r"  +", " ", text))


def _bare(text: str, gap: str = "") -> str:
    """The text without quotes and escapes, 'a'+'b' put together."""
    text = re.sub(r"[\"'] ?\+ ?[\"']", "", text)
    return re.sub(r"\\?[\"']", gap, text).translate(_ESCAPES)


def _split(text: str) -> list:
    """[(what stands before it, whether it is called with &, the command, what stands after it)].

    Inside quotes a separator is only text, but the two shells know different quotes and escapes. It is left alone
    only where both read it as text."""
    parts, begin, before, called = [], 0, "", False
    cmd_quoted, quote, stack = False, "", []                # quote: PowerShell's; stack: the ones around $( )
    blocks, seen, until, sets = 0, -1, 0, False             # cmd's ( ) that are open; how the command begins
    comment = False                                         # PowerShell's # it's
    cmd_escape = ps_escape = -1                             # the place of a character that ^ or ` makes plain
    for found in _SPECIAL.finditer(text):
        at, c = found.start(), found.group()
        in_cmd, in_ps = cmd_quoted or at == cmd_escape, quote != "" or comment or at == ps_escape
        if c == "#":
            comment = comment or (not in_ps and text[at - 1:at] in " ;,(){}|&\n")
            continue
        if c == "^":
            cmd_escape = at + 1 if not in_cmd else cmd_escape
            continue
        if c == "`":
            ps_escape = at + 1 if quote != "'" and at != ps_escape else ps_escape
            continue
        if c in "\"'":
            if c == '"' and at != cmd_escape:
                cmd_quoted = not cmd_quoted
            if at != ps_escape and not comment and quote in ("", c):
                quote = "" if quote else c
            continue
        if seen != begin and c in "(&|":                    # looked at once for each command, it can be long
            seen, sets, word = begin, _SETS.match(text, begin) is not None, _BLOCK.match(text, begin)
            until = len(text) if word.group().strip("@ ") else word.end()
        if c == "(":
            opens = not in_cmd and at <= until
            blocks += opens
            cut = not in_ps or (quote == '"' and at != ps_escape and text[at - 1:at] == "$")
            if cut:
                stack.append(quote)
                quote = ""
            cut = cut or opens
        elif c == ")":
            closes = blocks > 0 and not in_cmd              # cmd knows no ' and no `:  (echo it's there) else del a
            blocks -= closes
            cut = not in_ps or closes
            if not in_ps:
                quote = stack.pop() if stack else ""
        elif c == "\n":
            cut, cmd_quoted, comment = True, False, False
        else:
            cut = not in_ps or (c in "&|" and (not in_cmd or sets))
        if not cut:
            continue
        if at == begin and c == before and c in "&|":       # && and ||
            before, begin, called = c * 2, at + 1, False
            continue
        piece = text[begin:at]
        parts.append((before, called, piece, c))
        alone = c == "&" and before in _CUTS and not piece.strip()
        called = alone or (c == "&" and (piece.rstrip()[-1:] in ("=", ",") or bool(_CALLS.match(text, at))))
        goes_on = alone or (before == "|" and c == "\n" and not piece.strip())       # a pipe goes on in the next line
        before, begin = before if goes_on else c, at + 1
    parts.append((before, called, text[begin:], ""))
    return parts


def _names(word: str, first: bool = True) -> list:
    """[(name, what is glued to it)]: the programs a word can call. rd/s  C:\\x\\cmd.exe/c  Module\\Remove-Item"""
    if word.startswith(("http://", "https://")):
        return []
    front = re.split(r"[/,;=<>)}]", word, maxsplit=1)[0]
    ways = [(front, word[len(front):]), (word, "")]
    ending = _ENDING.search(word)
    if ending:
        ways.append((word[:ending.end()], word[ending.end():]))
    if "=" in word:
        ways.append((word.rsplit("=", 1)[1], ""))
    names = []
    for way, glued in ways:
        folders = re.split(r"[\\/]|^[a-z]:", way.rstrip(". :"))              # c:reg.exe
        name = _ENDING.sub("", folders[-1].lstrip("([{!@&"))
        language = name.rstrip(".0123456789")
        if name and not (len(folders) > 1 and name in _NO_FILE):
            names.append((language if language in _INLINE else name, glued))
    own = _OWN.match(word) if first else None
    return list(dict.fromkeys(names + ([(own.group(1), word[own.end():])] if own else [])))


def _hidden(token: str, called: bool) -> bool:
    """Is the name of the program in a variable, or put together?  %x%  !x!  r$v  C:\\x\\ca?c.exe  & $x"""
    word = re.sub(r"[\"']|%~dp0", "", token).lower()
    if "://" in word or _FOLDER.fullmatch(word):
        return False
    for name in (re.split(r"[/,;=]", word, maxsplit=1)[0].split("\\")[-1],
                 re.split(r"[\\/]", word.partition("=")[0])[-1]):
        if (re.search(r"%[^%\s]*%|%[~*\d]|(?<!\d)%[a-z]|!\w+!", name) or (called and name[:1] in ("$", "[", "("))
                or ("$" in name and (called or re.match(r"[a-z_.\\/~]", token.lower())))
                or (re.search(r"[*?\[]", name) and (called or "\\" in word or re.match(r"[a-z]:|\.{1,2}/", word)))):
            return True
    return False


def _cmdlet(name: str) -> str:
    """Why a PowerShell command is dangerous by its verb or by what it is about, or ""."""
    if "-" not in name or name in _HARMLESS or not re.fullmatch(r"[a-z]+-[a-z]\w*", name):
        return ""
    return _VERBS.get(name.partition("-")[0]) or ("changes how Windows is set up" if _SETS_UP.match(name) else "")


def _only_shows(name: str, args: str, known: dict) -> bool:
    """Asks for its help, or only lists something: netsh wlan show interfaces."""
    return args.strip() in _HELP or bool(
        name in _SHOWS and known.get(name) == _ALWAYS[name] and _SHOWS[name].match(" " + _bare(args).strip().lower()))


def _why(name: str, args: str, piped: bool, known: dict) -> str:
    """Why the program `name` is dangerous with these arguments, or ""."""
    if _only_shows(name, args, known):
        return ""
    if name in known and (len(name) > 3 or piped or args.strip() or name not in _ALWAYS):
        return known[name]                                  # a lone "rd" or "sc" is more often a word than a command
    if _cmdlet(name):
        return _cmdlet(name)
    if piped and name in ("cmd", "powershell", "pwsh", "wsl", "ssh"):
        return _FEEDS
    if name not in _RULES and name not in _INLINE:
        return ""
    bare = " " + _bare(args).strip()
    if name in _ITS_COMMAND:
        bare = _ITS_COMMAND[name].sub(r"\1", bare, count=1)
    for pattern, reason in _RULES.get(name, ()):
        if pattern.search(bare):
            return reason
    if name not in _INLINE:
        return ""
    last = ""
    for word in bare.lower().split():
        if word == "-" or _INLINE[name].fullmatch(word):
            return "runs code given in the command"
        if word == "-m" or (word[0] != "-" and last not in _TAKES_VALUE):
            return known.get(re.split(r"[\\/]", word)[-1], "")          # its script: what follows belongs to that
        last = word
    return _FEEDS if piped else ""


def _command(text: str, called: bool, piped: bool, known: dict, steps, depth: int) -> str:
    """Why one command is dangerous, by the name it starts with, or ""."""
    at = 0
    for _ in range(_MANY):
        next(steps)
        prefix = _PREFIX.match(text, at)
        while prefix:
            at = prefix.end()
            prefix = _PREFIX.match(text, at)
        if re.match(r"\.[\s\"'$]", text[at:at + 2]):        # . $x   runs it like & $x
            called, at = True, at + 1
            continue
        lead = _LEAD.match(text, at)
        if not lead:
            if at >= len(text):
                return _HIDES if called and text.endswith("(") else ""              # & ('de'+'l')
            at += 1                                         # a quote without its other half
            continue
        if _hidden(lead.group(), called):
            return _HIDES
        word, args = re.sub(r"[\"']", "", lead.group()).lower(), text[lead.end():]
        for name, glued in _names(word):
            reason = _why(name, glued + args, piped, known)
            if not reason and name in _RUNS_OTHERS and args.strip() not in _HELP:
                reason = _others(name, glued + args, known, steps, depth + 1)
            if reason:
                return reason
        if word.rstrip(".").endswith(_OPENS) and len(args.split(None, 3)) < 3:      # more is a sentence about it
            return "opens a file that runs code"
        assigned = _ASSIGNED.match(text, lead.end())
        if not assigned:
            return ""
        at = assigned.end()
    return _TANGLED


def _others(name: str, args: str, known: dict, steps, depth: int) -> str:
    """Why the command that `name` is asked to run is dangerous, or ""."""
    if depth > 4:
        return _TANGLED
    if _RUNS_OTHERS[name] == "any":
        for text in dict.fromkeys((_bare(args).strip(), _bare(args, " ").strip())):  # quotes protect nothing in there
            if name == "forfiles":
                text = re.sub(r"0x([0-9a-f]{2})", lambda code: chr(int(code.group(1), 16)), text, flags=re.I)
            reason = _commands(text, dict(known), steps, depth) or _any_word(text, known, steps, name)
            if reason:
                return reason
        return ""
    last = ""
    for looked, token in enumerate(_LEAD.finditer(args)):
        if last.lower() not in _WITH_VALUE:
            if looked >= _MANY:
                return _TANGLED
            reason = _command(args[token.start():], True, name == "xargs", known, steps, depth)
            if reason or (token.group()[0] not in '-/"' and last[:1] != "-"):            # start /b "title" command
                return reason
        last = token.group()
    return ""


def _any_word(text: str, known: dict, steps, runner: str = "") -> str:
    """Why a text is dangerous when any of its words can be the name of a program, or ""."""
    looked, last, waiting = 0, "-c", runner != ""           # waiting for the word that names the program
    for found in _ANY_WORD.finditer(text):
        next(steps)
        word = found.group().lower()
        names = _names(word, last in ("/c", "/k", "/r", "-c"))
        if word[0] == "/" or names and names[0][0] in _RUNS_OTHERS:         # cmd /cdel x   cmd/cdel x
            names += [name for part in re.split(r"/[ckr](?=.)", word)[1:] for name in _names(part)]
        elif word[0] == "-":                                                # Start-Process -FilePath:reg
            names += _names(word.partition(":")[2])
        for name, glued in names:
            if name in known or name in _RULES or name in _INLINE or _cmdlet(name):
                looked += 1
                args = glued + _REST.match(text, found.end()).group()
                reason = _why(name, args, False, known) or ("" if _only_shows(name, args, known) else known.get(name))
                if reason or looked > _MANY:
                    return reason or _TANGLED
        if names and names[0][0] in _RUNS_OTHERS:
            waiting, runner = True, names[0][0]
        elif waiting and word[0] not in "-/" and not _VALUE_NEXT.match(last):
            if _hidden(word, True) and not (
                    runner in ("powershell", "pwsh", "doskey") and _VALUE.match(text, found.start())):
                return _HIDES
            if word.endswith(_OPENS):
                return "opens a file that runs code"
            waiting = runner in ("sal", "nal", "set-alias", "new-alias", "doskey")
        last = word
    return ""


def _commands(text: str, known: dict, steps, depth: int = 0) -> str:
    """Why one of the commands in a text is dangerous, or "". `steps` runs out, which stops a text made to take long."""
    looked = fetched = unpacked = False
    for before, called, piece, after in _split(text):
        piece = piece.translate(_ESCAPES)
        if not piece.strip() and not called:
            continue
        piece = re.sub(r"^ ?\. ", ".", piece) if before == ")" else piece
        piece = re.sub(r"^ ?%\w+%", "x", piece) if before == ";" else piece       # set PATH=C:\x;%PATH%
        piece = piece.rstrip() + " " + after if after in ("(", "{") else piece
        reason = _command(piece, called, before == "|", known, steps, depth)
        if reason:
            return reason
        if _CODE.search((before if before in (")", "}") else "") + re.sub(r"\"[^\"]*\"|'[^']*'", "", piece)):
            return "runs .NET code or a hidden command"
        files = {re.split(r"[\\/:=>]", re.sub(r"^-o|^https?://[^/]*|\?.*", "", word))[-1]
                 for word in _bare(piece).lower().split()}
        names = {_ENDING.sub("", file) for file in files}
        if unpacked and names.isdisjoint(_WRITES) and any(file.endswith(_UNPACKED) for file in files):
            return "runs a file it has just written or fetched"
        fetched = fetched or not names.isdisjoint(("curl", "wget", "iwr", "invoke-webrequest"))
        unpacked = unpacked or (fetched and not names.isdisjoint(("tar", "expand-archive", "7z")))
        if "git" not in names and _SHORT_NAME.search(piece):
            return "hides which file it means behind a short name"
        if ">" in piece or not names.isdisjoint(_WRITES):
            if not looked and any(file.endswith(RUNS_WHEN_OPENED) for file in files):   # echo del x > a.bat
                looked, reason = True, _any_word(_bare(text), known, steps)
                if reason:
                    return reason
            for file in files:
                if file.endswith(RUNS_WHEN_OPENED + (".py", ".sh", ".pl", ".rb", ".php", ".mjs", ".cjs")):
                    known[file] = known[file.rpartition(".")[0]] = "runs a file it has just written or fetched"
    return ""


def dangerous(cmd) -> str:
    """Why this command is dangerous on Windows, in a few plain words, or "" when nothing was found. Never raises."""
    try:
        if not isinstance(cmd, str) or not cmd.strip():
            return ""
        text = _plain(cmd)
        if len(text) > _LONGEST:
            return _TANGLED
        low = _bare(text).replace("\n", " ").lower()
        for pattern, reason in _ANYWHERE:
            if pattern.search(low):
                return reason
        for names in _VARIABLE.findall(low):
            if SECRET_NAME_RE.search("".join(names)):
                return "shows a key or a password"
        if _PIECES.search(text.translate(_ESCAPES)):
            return "puts a text together from pieces, which can hide what it runs"
        if ">" in low and _ENTERS.search(low):
            return _IN_WINDOWS
        aims = _COPIED.sub(r"\1\2 x", _BY_PATH.sub(r"\1 ", low))
        target = next((reason for pattern, reason in _TARGETS if pattern.search(aims)), "")
        known = {**_ALWAYS, **(dict.fromkeys(_WRITES, target) if target else {})}
        # Where the two shells disagree about what is inside quotes, a quote is open at the end of its line, or a
        # command in quotes has quotes of its own, it is read a second time and nothing counts as quoted.
        lines = text.split("\n")
        unclear = ('@"' in text or "@'" in text or any(line.count('"') % 2 for line in lines)
                   or re.search(r'"[^"]*\$\([^)"]{0,300}"', text)                  # "$(x "y")"
                   or (len(lines) > 1 and any(line.count("'") % 2 for line in lines))
                   or (_NESTS.search(low) and (text.count('"') > 2 or "$(" in text))
                   or any(0x2018 <= ord(c) < 0x2020 for c in cmd))
        text = re.sub(r"(\bfor /f\b[^\n(]{0,200}\( ?)['`]", r"\1", text, flags=re.I)           # in ('command')
        joined = re.sub(r"\^\n|[\"'] ?\+ ?[\"']", "", text).replace("`\n", " ")
        steps = iter(range(_STEPS))
        ways = [text, joined, text.replace(";", " ")]                               # cmd reads ; as a space
        if unclear:
            ways += [_bare(_CONDITION.sub(r"\1x", way).replace('"(', ";(").replace("#", "")) for way in ways]
        for way in dict.fromkeys(ways):
            reason = _commands(way, dict(known), steps)
            if reason:
                return reason
        return ""
    except Exception:                                       # no steps left, too
        return _TANGLED
