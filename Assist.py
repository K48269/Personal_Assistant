import os
import platform
import subprocess
import tempfile
import time
import ollama

IS_WINDOWS = platform.system() == "Windows"
SHELL_NAME = "PowerShell" if IS_WINDOWS else "bash"
TIMEOUT_SECONDS = 600  # 10 minutes

# Signals in a command's output that indicate it failed due to lack of
# admin/elevated rights - not guessed upfront, only checked after a real
# failure, so we don't ask for elevation unless it's actually needed.
PERMISSION_ERROR_SIGNALS = [
    "access is denied", "access to the path", "unauthorizedaccessexception",
    "permission denied", "requires elevation", "administrator privileges",
    "must be an administrator", "run as administrator", "you must be an admin",
    "denied", "elevated",
]

# Commands that are never allowed, even with approval.
BLOCKED_WORDS = [
    "invoke-expression", "iex ", "iex(", "downloadstring", "downloadfile",
    "| bash", "| sh", "curl | ", "wget | ",
]

SYSTEM_PROMPT = f"""You are an agent running on {"Windows" if IS_WINDOWS else "Linux"}.
When the user asks for something that needs a system command, call the
run_command tool with a {SHELL_NAME} command as the "cmd" argument.

Write plain {SHELL_NAME} code - do not wrap it in `powershell -Command "..."`
or `bash -c "..."`. Use forward slashes in file paths.
For the Desktop folder on Windows, always use exactly this pattern:
"$([Environment]::GetFolderPath('Desktop'))/filename.ext"
Never put a backslash before a dollar sign, e.g. \\$env:... is invalid.

To install software:
- On Windows, use choco (e.g. "choco install -y <package>").
- On Linux, use apt (e.g. "sudo apt-get install -y <package>") or pip for Python packages.
- Never use Invoke-Expression (iex), DownloadString, or DownloadFile to fetch and run remote
  scripts/installers. If choco/apt/pip cannot install something, say so instead of improvising
  a manual download-and-execute chain.
"""

TOOLS = [{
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
}]


def ask_model_for_command(question: str):
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]
    try:
        response = ollama.chat(model="llama3.1", messages=messages, tools=TOOLS)
    except Exception as e:
        print(f"Could not reach Ollama: {e}")
        return None

    tool_calls = response["message"].get("tool_calls")
    if not tool_calls:
        return None
    return tool_calls[0]["function"]["arguments"].get("cmd")


def is_blocked(cmd: str) -> bool:
    cmd_lower = cmd.lower()
    return any(word in cmd_lower for word in BLOCKED_WORDS)


def looks_like_permission_error(output: str) -> bool:
    output_lower = output.lower()
    return any(signal in output_lower for signal in PERMISSION_ERROR_SIGNALS)


def user_approves_elevation(cmd: str) -> bool:
    print(f"\nThis command failed without admin rights:\n   {cmd}")
    print("It looks like it needs administrator privileges to succeed.")
    answer = input("Re-run this command as Administrator? (y/n): ").strip().lower()
    return answer == "y"


def write_temp_script(cmd: str) -> str:
    suffix = ".ps1" if IS_WINDOWS else ".sh"
    with tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False) as f:
        f.write(cmd)
        return f.name


def run_normal_windows(script_path: str) -> str:
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_path],
        capture_output=True, text=True, timeout=TIMEOUT_SECONDS
    )
    return result.stdout.strip() or result.stderr.strip()


def run_elevated_windows(script_path: str) -> str:
    """Launch script_path in an elevated PowerShell (triggers a UAC prompt),
    redirect its output to a temp file (can't pipe stdout from an elevated
    child process directly), then read that file back once it finishes."""
    out_path = script_path + ".out.txt"

    inner = f'& "{script_path}" *> "{out_path}"'
    launcher = (
        f"Start-Process powershell -Verb RunAs -Wait -ArgumentList "
        f"'-NoProfile -ExecutionPolicy Bypass -Command \"{inner}\"'"
    )

    subprocess.run(["powershell", "-NoProfile", "-Command", launcher])

    for _ in range(10):
        if os.path.exists(out_path):
            break
        time.sleep(0.3)

    if os.path.exists(out_path):
        with open(out_path, "r", errors="replace") as f:
            output = f.read().strip()
        os.remove(out_path)
        return output or "(elevated command completed with no output)"
    return "(could not capture output - the UAC prompt may have been cancelled)"


def run_normal_linux(script_path: str) -> str:
    result = subprocess.run(["bash", script_path], capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    return result.stdout.strip() or result.stderr.strip()


def run_elevated_linux(script_path: str) -> str:
    result = subprocess.run(["sudo", "bash", script_path], capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    return result.stdout.strip() or result.stderr.strip()


def run_command(cmd: str) -> str:
    cmd = cmd.replace("\\$", "$")

    if is_blocked(cmd):
        return ("Blocked: this command downloads and executes remote content "
                "(iex/DownloadString or similar), which is never permitted.")

    script_path = write_temp_script(cmd)

    try:
        # 1. Try running as a normal user first - no assumptions, no upfront prompt.
        if IS_WINDOWS:
            output = run_normal_windows(script_path)
        else:
            output = run_normal_linux(script_path)

        # 2. Only if it actually failed due to permissions, ask to elevate.
        if looks_like_permission_error(output):
            if user_approves_elevation(cmd):
                if IS_WINDOWS:
                    output = run_elevated_windows(script_path)
                else:
                    output = run_elevated_linux(script_path)
            else:
                output = "Command declined - not re-run with elevation."

        return output

    except subprocess.TimeoutExpired:
        return f"Error: command timed out after {TIMEOUT_SECONDS} seconds."


def main():
    print(f"Agent ready on {'Windows' if IS_WINDOWS else 'Linux'}. Type 'exit' to stop.\n")
    print("Commands run as a normal user first; elevation is only requested if one actually fails on permissions.\n")

    while True:
        question = input("What are you looking for? > ").strip()
        if question.lower() in ("exit", "quit"):
            print("Goodbye!")
            break
        if not question:
            continue

        cmd = ask_model_for_command(question)
        if not cmd:
            print("The model didn't return a command to run.\n")
            continue

        print(f"\nRunning command:\n{cmd}\n")
        output = run_command(cmd)
        print(f"Output:\n{output}\n")


if __name__ == "__main__":
    main()