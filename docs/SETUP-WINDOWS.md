# Set up HERA on Windows

**Never run for real:** the Windows path has never been run on a real Windows PC by the authors. The script was
written from Microsoft's documentation and checked only with text tests and stand-ins. Your first run is the first
real one. If anything looks wrong, send the output and, from inside Ubuntu, `~/hera/.venv/bin/hera doctor --report`.

HERA cannot run tasks on plain Windows (it has no sandbox there). Setup therefore turns on **WSL2**, a real Linux
(Ubuntu) inside Windows, and installs HERA in it. Needs Windows 10 build 19041 or newer, or Windows 11
(Microsoft's WSL install page says so).

## 1. Run the setup (twice)

1. Unzip HERA to a simple folder, for example `C:\hera`.
2. Double-click **`Setup-Windows.cmd`**. It looks for WSL2 and Ubuntu. If missing, it shows
   the command `wsl.exe --install -d Ubuntu` and asks once (`[y/N]`, default No). After your yes, Windows asks for
   administrator permission.
3. **Restart Windows** when asked.
4. Open **Ubuntu** from the Start menu once. It asks you to pick a username and password. Do that, then close it.
5. Double-click **`Setup-Windows.cmd`** again. It copies HERA into Ubuntu's own home folder (`~/hera`, never
   `C:`), then runs the Linux setup inside it. That step may ask for your Ubuntu password (for `sudo`) and offers to
   install `python3`, `python3-venv`, `git` and `bubblewrap`. Details: [SETUP-LINUX.md](SETUP-LINUX.md).

To look without changing anything, open a Command Prompt in the folder and run
`Setup-Windows.cmd -CheckOnly`. To never install, use `-NoInstall`.

It never uses winget, never runs a downloaded script, changes no registry or Defender settings and never turns
on a different PowerShell policy for your whole PC (only for its own run).

## 2. Using HERA afterwards

Open **Ubuntu** from the Start menu. Then `~/hera/.venv/bin/hera doctor`. If setup offered a `hera` shortcut and you
said yes, you can type just `hera`.

## 3. Your model server and WSL2

This is the one thing that trips people up. If **Ollama or LM Studio runs on Windows**, it listens on Windows's
`127.0.0.1`. Inside WSL2 (Ubuntu), `127.0.0.1` is **Ubuntu itself**, not Windows. So `~/hera/.venv/bin/hera setup` inside Ubuntu
finds no model server, and `~/hera/.venv/bin/hera providers check` fails. HERA only talks to `127.0.0.1` by design, so there are
two ways to fix it:

**Option A (recommended): run Ollama inside Ubuntu.** In Ubuntu, follow Ollama's official Linux instructions at
https://ollama.com/download (HERA's setup never installs it for you). Then `ollama pull <model>`, and run
`~/hera/.venv/bin/hera setup`. The model runs on the CPU unless your GPU is set up for WSL2, so it may be slow.
GPU support in WSL2 is something we have not confirmed; check Ollama's and Microsoft's pages.

**Option B: turn on Windows 11 "mirrored" networking**, so Ubuntu and Windows share `127.0.0.1`.
Microsoft's networking page says this needs **Windows 11 22H2 or newer**.

1. In Windows, open File Explorer and type `%UserProfile%` in the address bar. Create or edit the file `.wslconfig`
   there (note the leading dot).
2. Put exactly these two lines in it:
   ```
   [wsl2]
   networkingMode=mirrored
   ```
3. In a Windows Command Prompt run `wsl --shutdown`, then open Ubuntu again.
4. Start your model server on Windows. Run `~/hera/.venv/bin/hera setup` inside Ubuntu.

Microsoft's page says Linux can then reach Windows servers at `127.0.0.1`. Not confirmed from Microsoft's docs:
whether Ollama or LM Studio must also be set to listen on `127.0.0.1` specifically (their defaults are expected
to work), and the exact steps for the Windows firewall. If it does not work, use Option A.
`.wslconfig` affects every WSL2 Ubuntu on your PC.
