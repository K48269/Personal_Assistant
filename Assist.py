import json
import os
import platform
import re
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET

import ollama

IS_WINDOWS = platform.system() == "Windows"
SHELL_NAME = "PowerShell" if IS_WINDOWS else "bash"
TIMEOUT_SECONDS = 600  # 10 minutes
MODEL = "llama3.1"
MAX_STEPS = 5            # max tool calls per question
MAX_RESULT_CHARS = 4000  # truncate tool output sent back to the model
NEWS_EDITION = "hl=en-US&gl=US&ceid=US:en"  # change for a different region

PERMISSION_ERROR_SIGNALS = [
    "access is denied", "access to the path", "unauthorizedaccessexception",
    "permission denied", "requires elevation", "administrator privileges",
    "must be an administrator", "run as administrator", "you must be an admin",
]

BLOCKED_WORDS = [
    "invoke-expression", "iex ", "iex(", "downloadstring", "downloadfile",
    "| bash", "| sh", "curl | ", "wget | ",
]

SYSTEM_PROMPT = f"""You are an agent running on {"Windows" if IS_WINDOWS else "Linux"}.
You have four tools:

1. write_file(path, content) - create or overwrite a text file. ALWAYS use this to
   create or edit files. Never create files with shell commands, `python -c`, or echo.
   The path must end in a file name. Use a plain relative path like main.tf to save in the
   current folder, or Desktop/main.tf for the Desktop. Never guess a home folder or user name,
   and never put PowerShell syntax in the path.
2. fetch_news(topic) - get the latest news headlines about a topic. Use this for
   any request about news or current events. Never invent a command for news.
3. open_url(url) - open a web page in the user's default browser. For a search on a site,
   build the site's search URL yourself, e.g. https://www.flipkart.com/search?q=iphone+17 or
   https://www.google.com/search?q=your+query. The url must start with https://.
   Never use Start-Process, iexplore or other commands to open websites.
4. run_command(cmd) - run a {SHELL_NAME} command for everything else (listing files,
   system info, installing software, running scripts).

Rules for run_command:
- Write plain {SHELL_NAME} code. Do not wrap it in `powershell -Command "..."` or `bash -c "..."`.
- Use forward slashes in file paths.
- For the Desktop folder on Windows use exactly: "$([Environment]::GetFolderPath('Desktop'))/filename.ext"
- Only use commands that really exist. Never invent cmdlets.
- To install software: on Windows use choco (choco install -y <package>); on Linux use
  apt (sudo apt-get install -y <package>) or pip.
- Never use Invoke-Expression (iex), DownloadString or DownloadFile to fetch and run remote scripts.

After a tool returns, read its output. If it failed, fix the problem and try again.
When the task is done, reply in plain text summarizing the result for the user.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": f"Run a {SHELL_NAME} command and return its output",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a text file with the given content. "
                           "Always use this instead of shell commands to create files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path, e.g. hello.py"},
                    "content": {"type": "string", "description": "Full file contents"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": "Open a web page in the user's default browser. "
                           "Use a full https:// URL; for site searches build the search URL.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "Full URL starting with https://"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_news",
            "description": "Fetch the latest news headlines about a topic.",
            "parameters": {
                "type": "object",
                "properties": {"topic": {"type": "string", "description": "e.g. 'AI', 'cricket'"}},
                "required": ["topic"],
            },
        },
    },
]


# ---------------------------------------------------------------- helpers

def ask_yes_no(prompt: str) -> bool:
    return input(f"{prompt} (y/n): ").strip().lower() == "y"


def truncate(text: str) -> str:
    if len(text) > MAX_RESULT_CHARS:
        return text[:MAX_RESULT_CHARS] + "\n...[output truncated]"
    return text


# ---------------------------------------------------------------- tool: fetch_news

def fetch_news(topic: str, limit: int = 8) -> str:
    url = (
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote(topic)
        + "&" + NEWS_EDITION
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            root = ET.fromstring(resp.read())
    except Exception as e:
        return f"Error fetching news: {e}"

    items = root.findall("./channel/item")[:limit]
    if not items:
        return f"No news found for '{topic}'."

    lines = []
    for i, item in enumerate(items, 1):
        title = item.findtext("title", "").strip()
        date = item.findtext("pubDate", "").strip()
        link = item.findtext("link", "").strip()
        lines.append(f"{i}. {title}\n   {date}\n   {link}")
    return "\n".join(lines)


# ---------------------------------------------------------------- tool: write_file

def get_desktop_path() -> str:
    """Real Desktop folder (handles OneDrive-redirected Desktops on Windows)."""
    if IS_WINDOWS:
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "[Environment]::GetFolderPath('Desktop')"],
                capture_output=True, text=True, timeout=15,
            )
            if r.stdout.strip():
                return r.stdout.strip()
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Desktop")


def resolve_path(path: str) -> str:
    path = path.strip().strip("\"'")
    # Model sometimes writes PowerShell syntax for the Desktop folder.
    path = re.sub(r"\$\(\[Environment\]::GetFolderPath\(['\"]Desktop['\"]\)\)",
                  lambda m: get_desktop_path(), path)
    # Plain "Desktop/file.txt" or "~/Desktop/file.txt"
    norm = path.replace("\\", "/")
    if norm.lower().startswith("desktop/"):
        path = os.path.join(get_desktop_path(), norm[len("desktop/"):])
    path = os.path.expandvars(os.path.expanduser(path))
    return os.path.abspath(path)


def write_file(path: str, content: str) -> str:
    abs_path = resolve_path(path)

    if os.path.isdir(abs_path):
        return (f"Error: '{abs_path}' is a folder, not a file. "
                "Give a full file path that ends in a file name, e.g. main.tf or Desktop/main.tf.")
    if any(part.lower() in ("username", "your_username", "user") for part in abs_path.replace("\\", "/").split("/")[1:]):
        return ("Error: the path contains a placeholder user name. "
                "Use a relative path like main.tf or Desktop/main.tf instead of guessing a home folder.")

    print(f"\nThe agent wants to write this file:\n   {abs_path}\n")
    print(content)
    print()
    if os.path.exists(abs_path):
        if not ask_yes_no("File already exists. Overwrite?"):
            return "Declined - file was not written."
    elif not ask_yes_no("Create this file?"):
        return "Declined - file was not written."

    try:
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
    except Exception as e:
        return f"Error writing file: {e}"
    return f"Wrote {len(content)} characters to {abs_path}"


# ---------------------------------------------------------------- tool: open_url

def open_url(url: str) -> str:
    url = url.strip().strip("\"'")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url  # model forgot the scheme, e.g. "flipkart.com"
    if not url.lower().startswith(("http://", "https://")):
        return "Error: only http:// and https:// links can be opened."

    print(f"\nThe agent wants to open this page in your browser:\n   {url}\n")
    if not ask_yes_no("Open it?"):
        return "Declined - the user did not approve opening this page."
    try:
        ok = webbrowser.open(url)
    except Exception as e:
        return f"Error opening browser: {e}"
    return f"Opened {url} in the default browser." if ok else f"Could not open a browser for {url}."


# ---------------------------------------------------------------- tool: run_command

def is_blocked(cmd: str) -> bool:
    cmd_lower = cmd.lower()
    return any(word in cmd_lower for word in BLOCKED_WORDS)


def looks_like_permission_error(output: str) -> bool:
    output_lower = output.lower()
    return any(signal in output_lower for signal in PERMISSION_ERROR_SIGNALS)


def write_temp_script(cmd: str) -> str:
    suffix = ".ps1" if IS_WINDOWS else ".sh"
    with tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False, encoding="utf-8") as f:
        f.write(cmd)
        return f.name


def combine_output(result) -> str:
    parts = [result.stdout.strip(), result.stderr.strip()]
    text = "\n".join(p for p in parts if p)
    if result.returncode != 0:
        text += f"\n[exit code {result.returncode}]"
    return text.strip() or "(command completed with no output)"


def run_normal(script_path: str):
    if IS_WINDOWS:
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_path]
    else:
        args = ["bash", script_path]
    return subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)


def run_elevated_windows(script_path: str) -> str:
    """Run the script in an elevated PowerShell (UAC prompt) and read its
    output back from a temp file, since stdout can't be piped from an
    elevated child process."""
    out_path = script_path + ".out.txt"
    wrapper_path = script_path + ".wrapper.ps1"

    esc = lambda p: p.replace("'", "''")
    with open(wrapper_path, "w", encoding="utf-8") as f:
        f.write(f"& '{esc(script_path)}' *> '{esc(out_path)}'")

    launcher = (
        "Start-Process powershell -Verb RunAs -Wait -ArgumentList "
        f"'-NoProfile','-ExecutionPolicy','Bypass','-File','\"{esc(wrapper_path)}\"'"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", launcher])

    for _ in range(10):
        if os.path.exists(out_path):
            break
        time.sleep(0.3)

    try:
        if os.path.exists(out_path):
            with open(out_path, "r", errors="replace") as f:
                output = f.read().strip()
            return output or "(elevated command completed with no output)"
        return "(could not capture output - the UAC prompt may have been cancelled)"
    finally:
        for p in (out_path, wrapper_path):
            if os.path.exists(p):
                os.remove(p)


def run_elevated_linux(script_path: str) -> str:
    return combine_output(
        subprocess.run(["sudo", "bash", script_path], capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    )


def run_command(cmd: str) -> str:
    cmd = cmd.replace("\\$", "$")

    if is_blocked(cmd):
        return ("Blocked: this command downloads and executes remote content "
                "(iex/DownloadString or similar), which is never permitted.")

    print(f"\nThe agent wants to run this {SHELL_NAME} command:\n\n{cmd}\n")
    if not ask_yes_no("Run it?"):
        return "Declined - the user did not approve this command."

    script_path = write_temp_script(cmd)
    try:
        result = run_normal(script_path)
        output = combine_output(result)

        # Only offer elevation if it actually failed on permissions.
        if result.returncode != 0 and looks_like_permission_error(output):
            print("\nThe command failed and looks like it needs administrator privileges.")
            if ask_yes_no("Re-run as Administrator?"):
                output = run_elevated_windows(script_path) if IS_WINDOWS else run_elevated_linux(script_path)
            else:
                output += "\n(User declined to re-run with elevation.)"
        return output

    except subprocess.TimeoutExpired:
        return f"Error: command timed out after {TIMEOUT_SECONDS} seconds."
    finally:
        if os.path.exists(script_path):
            os.remove(script_path)


# ---------------------------------------------------------------- agent loop

def dispatch(name: str, args: dict) -> str:
    try:
        if name == "run_command":
            return run_command(args["cmd"])
        if name == "write_file":
            return write_file(args["path"], args["content"])
        if name == "fetch_news":
            return fetch_news(args["topic"])
        if name == "open_url":
            return open_url(args["url"])
    except KeyError as e:
        return f"Error: missing argument {e} for tool '{name}'."
    return f"Error: unknown tool '{name}'. Available: run_command, write_file, fetch_news, open_url."


TOOL_NAMES = {"run_command", "write_file", "fetch_news", "open_url"}
SINGLE_ARG = {"run_command": "cmd", "fetch_news": "topic", "open_url": "url"}


def extract_text_tool_call(content: str):
    """llama3.1 sometimes prints a tool call as JSON text instead of making a
    real one. Find it and return (name, args), or None."""
    # Style 1: open_url("https://...") written as text
    m = re.search(r"\b(run_command|fetch_news|open_url)\(\s*([\"'])(.+?)\2\s*\)", content, re.S)
    if m and m.group(1) in SINGLE_ARG:
        return m.group(1), {SINGLE_ARG[m.group(1)]: m.group(3)}
    # Style 2: JSON object written as text
    decoder = json.JSONDecoder()
    for i, ch in enumerate(content):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(content[i:])
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("name") in TOOL_NAMES:
            args = obj.get("parameters") or obj.get("arguments")
            if isinstance(args, dict):
                return obj["name"], args
    return None


def run_agent(question: str) -> None:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]

    for _ in range(MAX_STEPS):
        try:
            response = ollama.chat(model=MODEL, messages=messages, tools=TOOLS)
        except Exception as e:
            print(f"Could not reach Ollama: {e}\n")
            return

        message = response["message"]
        messages.append(message)

        tool_calls = message.get("tool_calls")
        if tool_calls:
            actions = [(c["function"]["name"], c["function"]["arguments"]) for c in tool_calls]
        else:
            content = message.get("content", "") or ""
            fallback = extract_text_tool_call(content)
            if not fallback:
                print(f"\n{content.strip() or '(no response)'}\n")
                return
            actions = [fallback]

        for name, args in actions:
            result = truncate(dispatch(name, args))
            print(f"\n[{name} result]\n{result}\n")
            messages.append({"role": "tool", "content": result})

    print("Stopped: reached the maximum number of steps for one request.\n")


def main():
    print(f"Agent ready on {'Windows' if IS_WINDOWS else 'Linux'} using {MODEL}. Type 'exit' to stop.")
    print("Every command and file write asks for your approval first.\n")

    while True:
        question = input("What are you looking for? > ").strip()
        if question.lower() in ("exit", "quit"):
            print("Goodbye!")
            break
        if not question:
            continue
        run_agent(question)


if __name__ == "__main__":
    main()