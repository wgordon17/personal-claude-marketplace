def o($n): "<" + $n + ">";
def c($n): "</" + $n + ">";
def body:
  if (.message.content|type)=="string" then .message.content
  else ([.message.content[]?|select(.type=="text")|.text]|join("\n")) end;
def trim: gsub("^\\s+|\\s+$"; "");
def noise: test("^\\s*(<" + "local-command-|<" + "bash-std|" + o("task-notification")
  + "|<" + "agent-message|" + o("conversation_context")
  + "|\\[Request interrupted|\\[Image|This session is being continued"
  + "|Another Claude session sent|Generate a title that|Update on pull request"
  + "|Continue where you left off\\.|Usage reset|Context handoff"
  + "|Check for new, useful updates|You write concise git commit messages)");

( select(.type=="attachment" and .attachment.type=="queued_command"
         and .attachment.origin.kind=="human"
         and (.attachment.prompt|type)=="string")
  | {kind:"queued", uuid, sessionId, ts:.timestamp, cwd, branch:.gitBranch,
     viaT3:false, text:.attachment.prompt}
  | select(.text|test("\\S")) ),
( select(.type=="user" and (has("toolUseResult")|not) and (.isMeta|not)
         and (.isCompactSummary|not) and (.isSidechain|not)
         and ((.turnOrigin//"-")|IN("peer","scheduled","task_notification")|not)
         and ((.origin.kind//"human")=="human")
         and ((.promptSource//"-")!="system"))
  | (.promptSource=="sdk" or .turnOrigin=="sdk") as $viaT3
  | {uuid, sessionId, ts:.timestamp, cwd, branch:.gitBranch} as $meta
  | (body|gsub(o("system-reminder") + "[\\s\\S]*?" + c("system-reminder");"")) as $t
  | (($t|capture("^\\s*(?:" + o("command-message") + "[^<]*" + c("command-message") + "\\s*)?" + o("command-name") + "(?<x>[^<]*)" + c("command-name")))? // null) as $slash
  | if ($slash != null) then
      ($slash.x|trim|ltrimstr("/")) as $cmd
      | ((($t|capture(o("command-args") + "(?<a>[\\s\\S]*?)" + c("command-args"))|.a)? // "")|trim) as $args
      | if ($cmd|test("\\S")) then
          {kind:"slash", cmd:("/" + $cmd),
           text:("/" + $cmd + (if ($args != "") then " " + $args else "" end))}
        else empty end
    elif ($t|test("^\\s*" + o("bash-input"))) then
      {kind:"bash",
       text:(($t|capture(o("bash-input") + "(?<a>[\\s\\S]*?)" + c("bash-input"))|.a)? // "")}
    elif ($t|noise) then empty
    else {kind:"prompt", text:$t} end
  | . + $meta + {viaT3:$viaT3}
  | select(.text|test("\\S")) )
