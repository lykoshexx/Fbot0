"""engine.py -- runs the fbot7 bot (with its tools) as a plain Python object, no terminal needed.

    eng = Engine(bot_dir, notes_dir) # bot_dir = folder with the bot files; notes_dir = where notebook.json is kept
    eng.load()                       # loads tokenizer + weights (a few seconds)
    text = eng.reply("hello")        # one chat turn, returns the reply text
    eng.new_chat()                   # forget the conversation

The model code in fbot7.py / fbot7_tools.py is used unchanged: this file only drives its chat loop the same way
fbot7.main() does, and catches what it prints.
"""
import contextlib
import glob
import io
import json
import os
import re
import shutil
import sys

PREFIX = "assistant> "


def join_parts(folder, name="model.npz"):
    """If model.npz is missing but model.npz.part1, .part2 ... exist, glue them together."""
    target = os.path.join(folder, name)
    if os.path.exists(target):
        return target
    parts = sorted(glob.glob(target + ".part*"),
                   key=lambda p: int(re.search(r"part(\d+)$", p).group(1)))
    if not parts:
        return None
    tmp = target + ".tmp"
    with open(tmp, "wb") as out:
        for p in parts:
            with open(p, "rb") as f:
                shutil.copyfileobj(f, out, 1 << 20)
    os.replace(tmp, target)
    return target


def prepare_folder(src, dst):
    """Copy the bot files from src (inside the app) to dst (writable app storage). Only copies what is missing or
    changed in size, so a restart is instant."""
    os.makedirs(dst, exist_ok=True)
    for fn in sorted(os.listdir(src)):
        s, d = os.path.join(src, fn), os.path.join(dst, fn)
        if not os.path.isfile(s):
            continue
        if fn.endswith(".pyc"):
            continue
        if (not os.path.exists(d)) or os.path.getsize(d) != os.path.getsize(s):
            shutil.copyfile(s, d)
    join_parts(dst)
    # parts are no longer needed once glued; free the space
    if os.path.exists(os.path.join(dst, "model.npz")):
        for p in glob.glob(os.path.join(dst, "model.npz.part*")):
            try:
                os.remove(p)
            except OSError:
                pass
    return dst


class _Capture(io.TextIOBase):
    def __init__(self, on_text=None):
        self.buf = ""
        self.on_text = on_text

    def writable(self):
        return True

    def write(self, s):
        self.buf += s
        if self.on_text:
            t = current_reply(self.buf)
            if t:
                self.on_text(t)
        return len(s)

    def flush(self):
        pass


def current_reply(buf):
    i = buf.rfind(PREFIX)
    if i < 0:
        return ""
    return buf[i + len(PREFIX):].strip()


def tool_used(buf):
    m = re.findall(r"^\s*\[tool: (.*?)\]\s*$", buf, re.M)
    return m[-1] if m else None


class Engine:
    def __init__(self, data_dir, notes_dir=None):
        self.dir = data_dir
        self.notes_dir = notes_dir or data_dir
        self.fb = None
        self.ft = None
        self.tok = None
        self.gpt = None

    def load(self):
        if self.gpt is not None:
            return
        join_parts(self.dir)
        if self.dir not in sys.path:
            sys.path.insert(0, self.dir)
        import fbot7_tools as ft            # imports fbot7 as well
        fb = ft.install()                    # chat turns now understand <CALL> tool requests
        self.net_error = None
        _orig_get = ft._get_json             # the search tool swallows network errors: note the last one

        def _noting_get(url):
            try:
                return _orig_get(url)
            except Exception as ex:
                self.net_error = "%s: %s" % (type(ex).__name__, ex)
                raise
        ft._get_json = _noting_get
        ft.NOTES_PATH = os.path.join(self.notes_dir, "notebook.json")
        with contextlib.redirect_stdout(io.StringIO()):
            fb.load_settings()
            if fb.SETTINGS["size"] in fb.SIZE_PRESETS:
                fb.CONFIG.update(fb.SIZE_PRESETS[fb.SETTINGS["size"]])
            tok = fb.build_or_load_tokenizer()
            gpt = fb.ConfigurableGPT(vocab_size=tok.vocab_size, **fb.CONFIG)
            loaded, meta = fb.load_model(gpt)
        if not loaded:
            raise RuntimeError("model.npz not found in " + self.dir)
        fb.to_float32(gpt)                   # inference only: half the memory, faster
        self.fb, self.ft, self.tok, self.gpt = fb, ft, tok, gpt
        try:                                 # the context window you last chose (:window N)
            with open(os.path.join(self.notes_dir, "window.json")) as f:
                fb.HISTORY_WINDOW["turns"] = max(0, int(json.load(f)["turns"]))
        except Exception:
            pass
        try:                                 # what the bot remembered of the last conversation
            with open(os.path.join(self.notes_dir, "history.json")) as f:
                fb.HISTORY[:] = [(str(u), str(r)) for u, r in json.load(f)]
            fb._trim_history()
        except Exception:
            pass

    def save_history(self):
        try:
            with open(os.path.join(self.notes_dir, "history.json"), "w") as f:
                json.dump([list(x) for x in self.fb.HISTORY], f)
        except Exception:
            pass

    COMMANDS = (":window", ":new", ":history", ":obs")
    HELP = ("Commands you can type in the chat:\n"
            ":window N  - how many of the last exchanges the bot remembers (0 = no limit)\n"
            ":window    - show the current window\n"
            ":new       - forget the conversation\n"
            ":history   - show the conversation so far\n"
            ":obs text  - set what the bot sees (:obs off clears it)")

    def command(self, line):
        """Run a chat command (the same ones fbot7 has in the terminal). Returns the text to show."""
        line = line.strip()
        cmd = line.split(maxsplit=1)[0].lower()
        if cmd == ":help":
            return self.HELP
        if cmd not in self.COMMANDS:
            return "I do not know that command.\n" + self.HELP
        line = cmd + line[len(cmd):]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.fb.handle_command(line, self.tok, [], "", self.gpt, None, {})
        if cmd == ":window":
            try:
                with open(os.path.join(self.notes_dir, "window.json"), "w") as f:
                    json.dump({"turns": self.fb.HISTORY_WINDOW["turns"]}, f)
            except OSError:
                pass
        self.save_history()
        return buf.getvalue().strip()

    def new_chat(self):
        if self.fb:
            del self.fb.HISTORY[:]
            self.save_history()

    def reply(self, user, on_text=None):
        """One chat turn. on_text(text_so_far) is called while the reply is being written."""
        fb = self.fb
        self.net_error = None
        cap = _Capture(on_text)
        with contextlib.redirect_stdout(cap):
            new_ids = fb.stream_generate(self.gpt, self.tok, user, obs=fb.CURRENT_OBS["text"])
        if fb.SETTINGS.get("checkmode"):
            decoded = self.tok.decode(new_ids)
            with contextlib.redirect_stdout(io.StringIO()):
                fb.apply_auto_profile(decoded)
            m = re.search(r"<REPLY>\s*(.*?)\s*</REPLY>", decoded, re.S)
            if m:
                fb.HISTORY.append((user, " ".join(m.group(1).split())))
                fb._trim_history()
                self.save_history()
        text, tool = current_reply(cap.buf), tool_used(cap.buf)
        if tool and tool.startswith("search") and text == self.ft.NOTHING_FOUND and self.net_error:
            text = "I could not reach the internet for that search.\n(" + self.net_error[:200] + ")"
        return text, tool
