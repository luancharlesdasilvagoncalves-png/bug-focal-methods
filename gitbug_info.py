#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gitbug_info.py - coleta, de forma automática, as informações de um bug do GitBug-Java.

Uso:
    python gitbug_info.py --draw --csv                  # sorteia bugs, um único CSV
    python gitbug_info.py jhy-jsoup-29be991198d3        # id como em `gitbug-java bids`
    python gitbug_info.py jhy-jsoup-29be991198d3 --csv
    python gitbug_info.py jhy-jsoup-29be991198d3 --trace
    python gitbug_info.py jhy-jsoup 29be99 --output ./dados --verify --with-source
    python gitbug_info.py jhy-jsoup-29be991198d3 --fetch-report-dates --method-history
    python gitbug_info.py jhy-jsoup-29be991198d3 --no-run      # sem Docker: sem pilha e sem método focal
    python gitbug_info.py --project-path ./meu-projeto --source-file src/main/java/p/A.java --line 42
    python gitbug_info.py --project-path ./meu-projeto --stack-trace erro.log

Entrada : id do bug (modo GitBug-Java), ou uma pasta de projeto e evidência de falha
          (modo projeto real).
Saída   : JSON com metadados do GitBug-Java; com --csv, gera também um CSV resumido
          (<bug>.csv), com uma linha por bug.

Requisitos:
    - GitBug-Java instalado, com `gitbug-java setup` já executado (--gitbug-home ou $GITBUG_HOME,
      ou `gitbug-java` no PATH), e Docker em execução
    - rodar dentro do ambiente Python do GitBug-Java (poetry), sem sudo
    - git
    - pip install tree-sitter tree-sitter-java   (AST para achar o método de cada linha)
    - modo projeto real: não exige GitBug-Java; requer --project-path e --source-file/--line
      ou --stack-trace para fornecer evidência da falha.

Testes de gatilho:
    Testes registrados nos metadados como falha antes da correção (buggy com o patch de teste;
    em bugs FAIL_PASS, o commit anterior) e como aprovados na versão corrigida.

Pilha de falha:
    O GitBug-Java não guarda pilhas nos metadados e `gitbug-java run` apaga os relatórios JUnit
    ao terminar. Por isso o script executa o `run` com um pequeno gancho que copia cada XML lido
    pelo GitBug-Java para <workdir>/<bug>/reports/<versão>. Cada execução roda o workflow inteiro,
    uma vez por versão; os relatórios são reaproveitados (use --rerun para executar de novo).

Método focal (modo GitBug-Java):
    Dois tipos de método são considerados:
      (1) o método que contém uma linha da pilha de falha de um teste de gatilho, obtida da
          execução da versão buggy;
      (2) o método de código-fonte alterado pela correção (bug_patch).
    Um método é focal somente se cumprir os dois requisitos. Frames de testes, JUnit, build e JDK
    não contam. Métodos criados pela correção não existem na versão buggy e ficam de fora.

Estrutura do JSON (schema_version 1.0):
    bug_id, project, commit_hash
    repository      : {program, url, vcs}
    report          : {id, url, title, created, resolved}        (datas só com --fetch-report-dates)
    versions        : {buggy: {...commit...}, fixed: {...commit...}}
    reproduction    : {commands, strategy, build_tool, trigger_tests, modified_classes, verification}
    changes         : {source_files, test_files, summary}         (arquivos, hunks e linhas)
    focal_method    : método focal principal; focal_methods lista todos os métodos focais
    focal_evidence  : {criterion, stack_source, tests_with_stack, tests_without_stack}
    trace           : (só com --trace) por teste de gatilho: código do teste, linha que falha, pilha de
                      chamadas com trechos de código e ligação com a correção; também grava <bug>_trace.md
    affected_methods: [{file, class, method, signature, kind, visibility, change_type, buggy{...}, fixed{...}}]
    non_method_changes: linhas alteradas fora de qualquer método (campos, imports, comentários...)
    temporal        : {datas dos commits, intervalo, histórico dos arquivos (e dos métodos, opcional)}
    provenance      : {data de geração, versão do schema, home e commit do GitBug-Java}

Atenção: a versão buggy é o commit anterior com o patch de teste (e o patch não-código) aplicado
na árvore de trabalho; por isso o diff dos testes é calculado entre os dois commits.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import filecmp
import functools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

SCHEMA_VERSION = "1.0"


class GitBugError(RuntimeError):
    pass


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Utilitários gerais
# --------------------------------------------------------------------------- #
def run(cmd, cwd=None, check=True) -> subprocess.CompletedProcess:
    p = subprocess.run(
        [str(c) for c in cmd], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors="replace",
    )
    if check and p.returncode != 0:
        detail = (p.stderr.strip() or p.stdout.strip())[-1500:]
        raise GitBugError(f"Comando falhou ({p.returncode}): {' '.join(str(c) for c in cmd)}\n{detail}")
    return p


def parse_dt(s: Optional[str]) -> Optional[dt.datetime]:
    """Interpreta datas ISO 8601 e variações comuns (JIRA '+0000', git '... -0500')."""
    if not s:
        return None
    s = s.strip()
    s = re.sub(r"\s+([+-]\d{2}:?\d{2})$", r"\1", s)
    s = re.sub(r"Z$", "+00:00", s)
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    if re.match(r"\d{4}-\d{2}-\d{2} \d", s):
        s = s.replace(" ", "T", 1)
    try:
        return dt.datetime.fromisoformat(s)
    except ValueError:
        return None


def delta_days(a: Optional[dt.datetime], b: Optional[dt.datetime]) -> Optional[float]:
    """Dias de a até b (b - a)."""
    if a is None or b is None:
        return None
    if (a.tzinfo is None) != (b.tzinfo is None):
        a = a.replace(tzinfo=a.tzinfo or dt.timezone.utc)
        b = b.replace(tzinfo=b.tzinfo or dt.timezone.utc)
    return round((b - a).total_seconds() / 86400.0, 4)


def delta_hours(a: Optional[dt.datetime], b: Optional[dt.datetime]) -> Optional[float]:
    """Horas de a até b (b - a)."""
    if a is None or b is None:
        return None
    if (a.tzinfo is None) != (b.tzinfo is None):
        a = a.replace(tzinfo=a.tzinfo or dt.timezone.utc)
        b = b.replace(tzinfo=b.tzinfo or dt.timezone.utc)
    return round((b - a).total_seconds() / 3600.0, 4)


def iso(d: Optional[dt.datetime]) -> Optional[str]:
    return d.isoformat() if d else None


# --------------------------------------------------------------------------- #
# GitBug-Java
# --------------------------------------------------------------------------- #
# Executa o CLI `gitbug-java` no mesmo interpretador, copiando cada XML do JUnit antes que o
# GitBug-Java apague a pasta .act-result. Argumentos: <cli> <destino> <argumentos do cli...>
CAPTURE_HOOK = """
import itertools, pathlib, runpy, shutil, sys
cli, dest, *rest = sys.argv[1:]
sys.path.insert(0, str(pathlib.Path(cli).parent))
from gitbugactions.actions.multi.junitxmlparser import JUnitXMLParser
original = JUnitXMLParser._get_test_results
counter = itertools.count()
def capture(self, file):
    if pathlib.Path(file).suffix == ".xml":
        shutil.copyfile(file, pathlib.Path(dest) / ("%06d.xml" % next(counter)))
    return original(self, file)
JUnitXMLParser._get_test_results = capture
sys.argv = [cli, *rest]
runpy.run_path(cli, run_name="__main__")
"""


def find_gitbug_home(arg: Optional[str]) -> Path:
    if arg:
        return Path(arg).expanduser().resolve()
    if os.environ.get("GITBUG_HOME"):
        return Path(os.environ["GITBUG_HOME"]).expanduser().resolve()
    exe = shutil.which("gitbug-java")
    if exe:
        return Path(exe).resolve().parent  # <home>/gitbug-java
    raise GitBugError("GitBug-Java não encontrado: use --gitbug-home, $GITBUG_HOME ou coloque 'gitbug-java' no PATH.")


class GitBugJava:
    def __init__(self, home: Path, python: Optional[str] = None):
        self.home = home
        self.bin = home / "gitbug-java"
        self.python = python or shutil.which("python") or sys.executable
        if not self.bin.is_file():
            raise GitBugError(f"Executável não encontrado: {self.bin}")

    @functools.cached_property
    def bugs(self) -> dict[str, dict]:
        """{bid: metadados}, lidos de data/bugs/<pid>.json (um objeto JSON por linha)."""
        base = self.home / "data" / "bugs"
        out: dict[str, dict] = {}
        for path in sorted(base.glob("*.json")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    bug = json.loads(line)
                    pid = bug["repository"].replace("/", "-")
                    out[f"{pid}-{bug['commit_hash'][:12]}"] = {**bug, "pid": pid}
        if not out:
            raise GitBugError(f"Nenhum bug encontrado em {base}")
        return out

    def find_bug(self, target: str, commit: Optional[str] = None) -> tuple[str, dict]:
        """Aceita 'dono-repo-hash' ou 'dono-repo hash' (hash completo ou prefixo único)."""
        if commit is None:
            m = re.fullmatch(r"(.+)-([0-9a-fA-F]{4,40})", target)
            if not m:
                raise GitBugError("Informe o bug como 'dono-repo-hash' (veja `gitbug-java bids`) ou 'dono-repo hash'.")
            target, commit = m.group(1), m.group(2)
        pid = target.replace("/", "-").lower()
        found = [(bid, b) for bid, b in self.bugs.items()
                 if b["pid"].lower() == pid and b["commit_hash"].startswith(commit.lower())]
        if len(found) != 1:
            why = "não encontrado" if not found else "ambíguo; use um hash mais longo"
            raise GitBugError(f"Bug {target}-{commit} {why}.")
        return found[0]

    def checkout(self, bid: str, fixed: bool, dest: Path) -> None:
        marker = dest / "gitbug.json"
        if marker.is_file():
            info = json.loads(marker.read_text(encoding="utf-8"))
            if bid.endswith(str(info.get("commit_hash", ""))[:12]) and info.get("fixed") == fixed:
                return
            raise GitBugError(f"{dest} contém outro checkout; apague-o ou use outro --workdir.")
        if dest.exists() and any(dest.iterdir()):
            raise GitBugError(f"{dest} já existe e não é um checkout completo do GitBug-Java; "
                              "apague-o ou use outro --workdir.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        cmd = [self.python, self.bin, "checkout", bid, dest] + (["--fixed"] if fixed else [])
        log(f"  gitbug-java checkout {bid} {dest}" + (" --fixed" if fixed else ""))
        run(cmd, cwd=self.home)
        if not marker.is_file():
            raise GitBugError(f"O checkout de {bid} não gerou {marker}.")

    def run_tests(self, workdir: Path, reports: Path, timeout: int = 0, rerun: bool = False,
                  act_cache_dir: Optional[str] = None) -> dict:
        """Executa o workflow da versão do checkout e devolve {(classe, teste): resultado}."""
        done = reports / ".complete"
        if done.is_file() and not rerun:
            log(f"  reaproveitando os relatórios de {reports}")
            return read_reports(reports)
        shutil.rmtree(reports, ignore_errors=True)
        reports.mkdir(parents=True)
        summary = workdir / ".gitbug-java" / "test-results.json"
        summary.unlink(missing_ok=True)
        cmd = [self.python, "-c", CAPTURE_HOOK, self.bin, reports, "run", workdir, f"--timeout={timeout}"]
        if act_cache_dir:
            cmd.append(f"--act_cache_dir={Path(act_cache_dir).expanduser().resolve()}")
        log(f"  gitbug-java run {workdir} (pode demorar vários minutos)...")
        p = run(cmd, cwd=self.home, check=False)  # sai com 1 quando há testes falhando
        (reports / "run.log").write_text(p.stdout + "\n" + p.stderr, encoding="utf-8")
        results = read_reports(reports)
        if not summary.is_file() or not results:
            detail = (p.stderr.strip() or p.stdout.strip())[-1500:]
            raise GitBugError(
                f"A execução em {workdir} não produziu resultados de teste (código {p.returncode}). "
                "Causas possíveis: Docker parado, setup incompleto, erro de compilação ou timeout. "
                f"Log: {reports / 'run.log'}\n{detail}")
        shutil.copyfile(summary, reports / "test-results.json")  # tem também a saída do act
        done.touch()
        return results

    def commit(self) -> Optional[str]:
        p = run(["git", "-C", self.home, "rev-parse", "HEAD"], check=False)
        return p.stdout.strip() or None


# Ordem de gravidade, para quando o mesmo teste aparece em mais de um relatório.
STATUS_RANK = {"skipped": 0, "passed": 1, "failed": 2}


def read_reports(reports: Path) -> dict:
    """Lê os XML do JUnit: {(classe, teste): {status, exception, message, trace}}."""
    results: dict[tuple, dict] = {}
    for path in sorted(reports.glob("*.xml")):
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError) as e:
            log(f"  aviso: relatório ilegível {path.name}: {e}")
            continue
        for case in root.iter("testcase"):
            bad = case.find("failure")
            if bad is None:
                bad = case.find("error")
            if bad is not None:
                item = {"status": "failed", "exception": bad.get("type"), "message": bad.get("message"),
                        "trace": bad.text or ""}
            else:
                status = "skipped" if case.find("skipped") is not None else "passed"
                item = {"status": status, "exception": None, "message": None, "trace": ""}
            key = (case.get("classname"), case.get("name"))
            if key not in results or STATUS_RANK[item["status"]] > STATUS_RANK[results[key]["status"]]:
                results[key] = item
    return results


def trigger_tests_of(bug: dict) -> list[dict]:
    """Testes que falham antes da correção e passam depois, segundo os metadados."""
    runs = bug["actions_runs"]
    before = runs[0 if bug["strategy"] == "FAIL_PASS" else 1] or []
    status = lambda t: [r["result"] for r in t["results"]]
    passing = {(t["classname"], t["name"]) for r in (runs[2] or []) for t in r["tests"]
               if all(s == "Passed" for s in status(t))}
    out: dict[tuple, dict] = {}
    for r in before:
        for t in r["tests"]:
            key = (t["classname"], t["name"])
            bad = next((x for x in t["results"] if x["result"] in ("Failure", "Error")), None)
            if bad and key in passing:
                out[key] = {"test": f"{key[0]}#{key[1]}", "classname": key[0], "name": key[1],
                            "exception": bad.get("type") or None, "message": bad.get("message") or None,
                            "stack_top": []}
    return list(out.values())


def issue_report(bug: dict) -> tuple:
    """(id, url, título) do primeiro relatório ligado ao commit; issues têm prioridade sobre PRs."""
    issues = sorted(bug.get("issues") or [], key=lambda i: bool(i.get("is_pull_request")))
    if not issues:
        return None, None, None
    i = issues[0]
    kind = "pull" if i.get("is_pull_request") else "issues"
    return i.get("id"), f"https://github.com/{bug['repository']}/{kind}/{i.get('id')}", i.get("title")


# --------------------------------------------------------------------------- #
# Git (repositório do projeto, usado só para metadados e histórico)
# --------------------------------------------------------------------------- #
class Repo:
    def __init__(self, path: Optional[str]):
        self.path = Path(path) if path else None

    @property
    def available(self) -> bool:
        return bool(self.path and self.path.exists())

    def git(self, *args, check=True):
        return run(["git", "--git-dir", self.path, *args], check=check)

    def commit(self, rev: str) -> Optional[dict]:
        if not self.available:
            return None
        fmt = "%H%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%s"
        p = self.git("show", "-s", f"--format={fmt}", rev, check=False)
        parts = p.stdout.strip().split("\x1f")
        if p.returncode != 0 or len(parts) < 9:
            return None
        return {
            "commit": parts[0], "parents": parts[1].split(), "author": parts[2], "author_email": parts[3],
            "author_date": parts[4], "committer": parts[5], "committer_email": parts[6],
            "commit_date": parts[7], "message_subject": parts[8],
        }

    def file_history(self, rev: str, path: str) -> Optional[dict]:
        if not self.available:
            return None
        p = self.git("log", "--follow", "--format=%H%x1f%cI", rev, "--", path, check=False)
        rows = [l.split("\x1f") for l in p.stdout.splitlines() if l.strip()]
        if p.returncode != 0 or not rows:
            return None
        return {
            "first_commit": {"commit": rows[-1][0], "date": rows[-1][1]},
            "last_change_before_buggy": {"commit": rows[0][0], "date": rows[0][1]},
            "commits_before_buggy": len(rows),
        }

    def range_history(self, rev: str, path: str, start: int, end: int) -> Optional[dict]:
        if not self.available:
            return None
        p = self.git("log", "-L", f"{start},{end}:{path}", "--format=%H%x1f%cI", "-s", rev, check=False)
        rows = [l.split("\x1f") for l in p.stdout.splitlines() if "\x1f" in l]
        if p.returncode != 0 or not rows:
            return None
        return {
            "introduced_or_first_seen": {"commit": rows[-1][0], "date": rows[-1][1]},
            "last_change_before_buggy": {"commit": rows[0][0], "date": rows[0][1]},
            "commits_touching_range": len(rows),
        }


# --------------------------------------------------------------------------- #
# Diff entre buggy e fixed
# --------------------------------------------------------------------------- #
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def diff_hunks(old: Optional[Path], new: Optional[Path]) -> list[dict]:
    """Hunks (git diff -U0) entre dois arquivos; None representa arquivo inexistente."""
    a = str(old) if old else os.devnull
    b = str(new) if new else os.devnull
    p = subprocess.run(
        ["git", "diff", "--no-index", "--no-color", "--no-ext-diff", "--no-renames", "-U0", "--", a, b],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
    )
    if p.returncode not in (0, 1):
        raise GitBugError(f"git diff falhou ({p.returncode}): {p.stderr.strip()}")
    hunks: list[dict] = []
    cur = None
    o_ln = n_ln = 0
    for line in p.stdout.splitlines():
        m = HUNK_RE.match(line)
        if m:
            cur = {
                "old_start": int(m.group(1)), "old_count": int(m.group(2) or 1),
                "new_start": int(m.group(3)), "new_count": int(m.group(4) or 1),
                "removed": [], "added": [],
            }
            hunks.append(cur)
            o_ln, n_ln = cur["old_start"], cur["new_start"]
        elif cur is not None:
            if line.startswith("-"):
                cur["removed"].append({"line": o_ln, "text": line[1:]})
                o_ln += 1
            elif line.startswith("+"):
                cur["added"].append({"line": n_ln, "text": line[1:]})
                n_ln += 1
    return hunks


# --------------------------------------------------------------------------- #
# AST: método que contém cada linha (tree-sitter-java)
# --------------------------------------------------------------------------- #
@dataclass
class MethodInfo:
    cls: str
    name: str
    kind: str
    signature: str
    start: int
    end: int
    ordinal: int = 0
    visibility: str = ""  # public, protected, private, package-private ou n/a (inicializadores)

    @property
    def key(self) -> tuple:
        return (self.cls, self.name, self.signature, self.ordinal)


class TreeSitterIndexer:
    TYPE_DECLS = {
        "class_declaration", "interface_declaration", "enum_declaration",
        "record_declaration", "annotation_type_declaration",
    }
    KINDS = {
        "method_declaration": "method",
        "constructor_declaration": "constructor",
        "compact_constructor_declaration": "constructor",
        "static_initializer": "static_initializer",
    }

    def __init__(self):
        try:
            import tree_sitter_java
            from tree_sitter import Language, Parser
        except ImportError as e:
            raise GitBugError("Faltam dependências da AST. Instale: pip install tree-sitter tree-sitter-java") from e
        ptr = tree_sitter_java.language()
        try:
            lang = Language(ptr)
        except TypeError:
            lang = Language(ptr, "java")
        try:
            parser = Parser(lang)
        except TypeError:
            parser = Parser()
            try:
                parser.language = lang
            except AttributeError:
                parser.set_language(lang)
        self.parser = parser

    @staticmethod
    def _t(node) -> str:
        return node.text.decode("utf-8", errors="replace") if node is not None else ""

    def _param_types(self, params) -> list[str]:
        types = []
        for ch in params.named_children:
            if ch.type == "formal_parameter":
                txt = self._t(ch.child_by_field_name("type")) + self._t(ch.child_by_field_name("dimensions"))
                types.append(re.sub(r"\s+", " ", txt).strip())
            elif ch.type == "spread_parameter":
                ty = next((c for c in ch.named_children if c.type not in ("modifiers", "variable_declarator")), None)
                types.append(re.sub(r"\s+", " ", self._t(ty)).strip() + "...")
        return types

    def _visibility(self, node, kind: str) -> str:
        """Visibilidade do método: o modificador declarado ou, sem modificador, o padrão do tipo
        que o contém (interface/anotação: public; construtor de enum: private; demais: package-private)."""
        if kind in ("static_initializer", "instance_initializer"):
            return "n/a"
        for ch in node.children:
            if ch.type == "modifiers":
                for mod in ch.children:
                    if mod.type in ("public", "protected", "private"):
                        return mod.type
        owner = node.parent
        while owner is not None:
            if owner.type in self.TYPE_DECLS:
                break
            if owner.type == "class_body" and owner.parent is not None and owner.parent.type in (
                    "object_creation_expression", "enum_constant"):
                owner = None  # classe anônima: usa o padrão de classe
                break
            owner = owner.parent
        if owner is not None:
            if owner.type in ("interface_declaration", "annotation_type_declaration"):
                return "public"
            if owner.type == "enum_declaration" and kind == "constructor":
                return "private"
        return "package-private"

    def index(self, path: Path) -> list[MethodInfo]:
        tree = self.parser.parse(path.read_bytes())
        package = ""
        methods: list[MethodInfo] = []
        seen: dict[tuple, int] = {}
        stack = [(tree.root_node, ())]
        while stack:
            node, scope = stack.pop()
            t = node.type
            if t == "package_declaration":
                package = re.sub(r"^\s*package\s+|\s*;\s*$", "", self._t(node)).strip()
            new_scope = scope
            if t in self.TYPE_DECLS:
                new_scope = scope + (self._t(node.child_by_field_name("name")),)
            elif t == "class_body" and node.parent is not None and node.parent.type in (
                    "object_creation_expression", "enum_constant"):
                new_scope = scope + ("<anon>",)
            kind = self.KINDS.get(t)
            if kind is None and t == "block" and node.parent is not None and node.parent.type == "class_body":
                kind = "instance_initializer"
            if kind:
                if kind == "static_initializer":
                    name, sig = "<clinit>", "<clinit>()"
                elif kind == "instance_initializer":
                    name, sig = "<init-block>", "<init-block>()"
                else:
                    name = self._t(node.child_by_field_name("name"))
                    params = node.child_by_field_name("parameters")
                    sig = f"{name}({', '.join(self._param_types(params) if params is not None else [])})"
                inner = "$".join(scope)
                cls = f"{package}.{inner}" if package and inner else (inner or package)
                k = (cls, name, sig)
                seen[k] = seen.get(k, -1) + 1
                methods.append(MethodInfo(cls, name, kind, sig, node.start_point[0] + 1,
                                          node.end_point[0] + 1, seen[k],
                                          visibility=self._visibility(node, kind)))
            for child in reversed(node.children):
                stack.append((child, new_scope))
        return methods


def make_indexer() -> TreeSitterIndexer:
    return TreeSitterIndexer()


def map_lines(methods: list[MethodInfo], lines: list[int]):
    """Associa cada linha ao método mais interno que a contém.
    Retorna ({chave_do_método: [linhas]}, [linhas fora de qualquer método])."""
    inside: dict[tuple, list[int]] = {}
    outside: list[int] = []
    for ln in sorted(set(lines)):
        best = None
        for m in methods:
            if m.start <= ln <= m.end and (best is None or (m.end - m.start) < (best.end - best.start)):
                best = m
        if best is None:
            outside.append(ln)
        else:
            inside.setdefault(best.key, []).append(ln)
    return inside, outside


def affected_methods(path: str, b: Optional[Path], f: Optional[Path], hunks: list[dict],
                     get_indexer: Callable, with_source: bool):
    indexer = get_indexer()
    old_methods = indexer.index(b) if b else []
    new_methods = indexer.index(f) if f else []
    removed = [x["line"] for h in hunks for x in h["removed"]]
    added = [x["line"] for h in hunks for x in h["added"]]
    old_touch, old_out = map_lines(old_methods, removed)
    new_touch, new_out = map_lines(new_methods, added)
    otab = {m.key: m for m in old_methods}
    ntab = {m.key: m for m in new_methods}

    texts: dict[Path, list[str]] = {}

    def snippet(p: Optional[Path], m: MethodInfo) -> Optional[str]:
        if p is None:
            return None
        if p not in texts:
            texts[p] = p.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(texts[p][m.start - 1:m.end])

    entries = []
    for k in dict.fromkeys(list(old_touch) + list(new_touch)):
        bm, fm = otab.get(k), ntab.get(k)
        entries.append(_entry(path, bm, fm, old_touch.get(k, []), new_touch.get(k, []),
                              snippet(b, bm) if (with_source and bm) else None,
                              snippet(f, fm) if (with_source and fm) else None))
    entries = _merge_signature_changes(entries)
    non_method = []
    if old_out:
        non_method.append({"file": path, "side": "buggy", "lines": old_out})
    if new_out:
        non_method.append({"file": path, "side": "fixed", "lines": new_out})
    return entries, non_method


def _entry(path, bm, fm, old_lines, new_lines, src_b, src_f) -> dict:
    ref = fm or bm
    change = "modified" if (bm and fm) else ("removed" if bm else "added")

    def side(m, lines, src):
        if m is None:
            return None
        d = {"start_line": m.start, "end_line": m.end, "changed_lines": lines}
        if src is not None:
            d["source"] = src
        return d

    return {
        "file": path, "class": ref.cls, "method": ref.name, "signature": ref.signature,
        "kind": ref.kind, "change_type": change,
        # visibilidade na versão buggy (a do método focal); se o método não existe nela, a da fixed
        "visibility": (bm or fm).visibility,
        "visibility_fixed": fm.visibility if fm else None,
        "buggy": side(bm, old_lines, src_b), "fixed": side(fm, new_lines, src_f),
    }


def _merge_signature_changes(entries: list[dict]) -> list[dict]:
    """removed + added com mesmo (classe, nome) e assinatura diferente => signature_changed."""
    groups: dict[tuple, dict[str, list[int]]] = {}
    for i, e in enumerate(entries):
        if e["change_type"] in ("removed", "added"):
            groups.setdefault((e["class"], e["method"]), {"removed": [], "added": []})[e["change_type"]].append(i)
    drop = set()
    for g in groups.values():
        if len(g["removed"]) == 1 and len(g["added"]) == 1:
            r, a = entries[g["removed"][0]], entries[g["added"][0]]
            a["change_type"] = "signature_changed"
            a["buggy"] = r["buggy"]
            a["visibility"] = r["visibility"]  # a da versão buggy
            a["previous_signature"] = r["signature"]
            drop.add(g["removed"][0])
    return [e for i, e in enumerate(entries) if i not in drop]


def collect_changes(paths: list[str], bdir: Path, fdir: Path, get_indexer, with_source: bool):
    """Compara os arquivos indicados (caminhos relativos) entre as árvores buggy e fixed."""
    files, methods, non_method = [], [], []
    for path in sorted(set(paths)):
        b = bdir / path if (bdir / path).is_file() else None
        f = fdir / path if (fdir / path).is_file() else None
        if b is None and f is None:
            continue
        if b and f:
            if filecmp.cmp(b, f, shallow=False):
                continue
            status = "modified"
        else:
            status = "added" if f else "removed"
        hunks = diff_hunks(b, f)
        files.append({
            "path": path, "status": status,
            "lines_added": sum(len(h["added"]) for h in hunks),
            "lines_removed": sum(len(h["removed"]) for h in hunks),
            "hunks": hunks,
        })
        m, n = affected_methods(path, b, f, hunks, get_indexer, with_source)
        methods += m
        non_method += n
    return files, methods, non_method


def patch_java_files(patch: str) -> list[str]:
    """Arquivos .java citados nos cabeçalhos 'diff --git' de um patch (lados a e b)."""
    found: list[str] = []
    for m in re.finditer(r"^diff --git a/(.+?) b/(.+)$", patch or "", re.M):
        for p in m.groups():
            p = p.strip()
            parts = Path(p).parts
            if p.endswith(".java") and ".." not in parts and not Path(p).is_absolute() and p not in found:
                found.append(p)
    return found


def export_commit_files(repo: "Repo", rev: str, paths: list[str], dest: Path) -> None:
    """Grava em `dest` o conteúdo dos arquivos no commit `rev` (ignora os que não existem nele)."""
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    for path in paths:
        p = subprocess.run(["git", "--git-dir", str(repo.path), "show", f"{rev}:{path}"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode == 0:
            (dest / path).parent.mkdir(parents=True, exist_ok=True)
            (dest / path).write_bytes(p.stdout)


# --------------------------------------------------------------------------- #
# Método focal: contém uma linha da pilha de falha E foi alterado pela correção
# --------------------------------------------------------------------------- #
# Usado pelo modo projeto real (análise de stack trace).
# O prefixo opcional cobre frames com módulo/class loader (ex.: 'at app//p.A.m(A.java:1)').
FRAME_RE = re.compile(r"at\s+(?:[\w.@-]*/)*([\w.$]+)\.([\w$<>]+)\(([\w$.-]+):(\d+)\)")

FOCAL_CRITERION = "linha_que_falha_e_metodo_alterado"


def _focal_result(m: dict, explanation: str, cand: list[dict], hits: dict[str, list[dict]]) -> dict:
    """`hits` mapeia cada teste às linhas da pilha de falha que caem dentro do método."""
    return {
        "file": m["file"], "class": m["class"], "method": m["method"], "signature": m["signature"],
        "kind": m["kind"], "change_type": m["change_type"],
        "visibility": m.get("visibility"),
        "is_public": m.get("visibility") == "public",
        "reason": FOCAL_CRITERION,
        "explanation": explanation,
        "n_affected": len(cand),
        "candidates": [f"{c['class']}.{c['signature']}" for c in cand],
        "failing_in_tests": sorted(hits),
        "failing_lines": [
            {"test": t, "line": f["line"], "stack_index": f["stack_index"],
             "is_exception_origin": f["is_exception_origin"]}
            for t in sorted(hits) for f in hits[t]
        ],
    }


def choose_focal(methods: list[dict], failures: dict[str, Optional[dict]],
                 tree: "JavaTree") -> Optional[dict]:
    """Identifica os métodos focais. Um método é focal se cumprir os dois requisitos:

      1. contém uma linha da pilha de falha de algum teste de gatilho (frames de código-fonte
         do projeto; frames de testes, JUnit, build e JDK não contam);
      2. foi alterado pela correção (método de código-fonte com trecho na versão buggy).

    `failures` mapeia cada teste de gatilho à falha (de parse_failing_tests) ou None.
    A ordem do resultado: mais testes que falham no método, depois o frame mais próximo da
    exceção, depois a ordem do diff. Retorna None se nenhum método cumprir os dois requisitos.
    """
    cand = [m for m in methods if not m.get("in_tests")]
    changed = [m for m in cand if m.get("buggy")]
    if not changed:
        return None

    hits: dict[int, dict[str, list[dict]]] = {}
    for test, fail in failures.items():
        if not fail:
            continue
        located = []  # (posição na pilha, frame, arquivo relativo) só de código-fonte do projeto
        for idx, fr in enumerate(fail["frames"]):
            loc = tree.find(fr["class"])
            if loc and loc[0] == "source":
                located.append((idx, fr, loc[2]))
        if not located:
            continue
        origin = located[0][0]  # frame de código-fonte mais próximo da exceção
        for idx, fr, rel in located:
            for ci, m in enumerate(changed):
                b = m["buggy"]
                if m["file"] == rel and b["start_line"] <= fr["line"] <= b["end_line"]:
                    hits.setdefault(ci, {}).setdefault(test, []).append(
                        {"stack_index": idx, "line": fr["line"], "is_exception_origin": idx == origin})
    if not hits:
        return None

    def depth(ci: int) -> int:
        return min(f["stack_index"] for fs in hits[ci].values() for f in fs)

    order = sorted(hits, key=lambda ci: (-len(hits[ci]), depth(ci), ci))
    results = []
    for ci in order:
        h = hits[ci]
        explanation = (f"o método contém a linha da pilha de falha de {len(h)} teste(s) de gatilho "
                       f"({', '.join(sorted(h))}) e foi alterado pela correção")
        results.append(_focal_result(changed[ci], explanation, cand, h))
    primary = dict(results[0])
    if len(results) > 1:
        primary["focal_methods"] = results
    return primary


# --------------------------------------------------------------------------- #
# Rastro do bug (--trace): teste -> linha que falha -> pilha -> correção
# --------------------------------------------------------------------------- #
def parse_stack(test: str, report: dict) -> dict:
    """Converte o <failure>/<error> de um relatório JUnit em uma falha.

    Devolve {test, exception, message, caused_by, frames}; cada frame é
    {class, method, file, line, raw}, na ordem da pilha (do mais interno ao mais externo).
    Só os frames da pilha principal entram em `frames`; linhas 'Caused by:' vão para `caused_by`.
    """
    exception, message = report.get("exception"), report.get("message")
    caused_by: list[str] = []
    frames: list[dict] = []
    in_cause = False
    for line in (report.get("trace") or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Caused by:"):
            in_cause = True
            caused_by.append(stripped[len("Caused by:"):].strip())
        elif stripped.startswith("at "):
            fm = FRAME_RE.match(stripped)
            if fm and not in_cause:
                frames.append({"class": fm.group(1), "method": fm.group(2), "file": fm.group(3),
                               "line": int(fm.group(4)), "raw": stripped})
        elif exception is None:
            head, _, msg = stripped.partition(": ")
            exception, message = head.strip(), (message or msg.strip() or None)
    return {"test": test, "exception": exception, "message": message,
            "caused_by": caused_by, "frames": frames}


class JavaTree:
    """Localiza o .java de uma classe em um checkout (inclusive em projetos multi-módulo)."""
    TEST_DIR = re.compile(r"(^|/)(tests?|testFixtures|src/\w*[Tt]est\w*)/")

    def __init__(self, root: Path, source_files: tuple = ()):
        self.root = root
        self.preferred = set(source_files)  # arquivos do bug_patch: são código-fonte
        self.by_name: dict[str, list[str]] = {}
        for p in sorted(root.rglob("*.java")):
            rel = p.relative_to(root).as_posix()
            if p.is_file() and not rel.startswith((".git/", ".act-result/", ".gitbug-java/")):
                self.by_name.setdefault(p.name, []).append(rel)

    def role(self, rel: str) -> str:
        if rel in self.preferred or "src/main/" in rel:
            return "source"
        return "test" if self.TEST_DIR.search(rel) else "source"

    def find(self, cls: str) -> Optional[tuple]:
        """(papel, caminho absoluto, caminho relativo) ou None se a classe não é do projeto."""
        want = cls.split("$")[0].replace(".", "/") + ".java"
        found = [r for r in self.by_name.get(want.rsplit("/", 1)[-1], [])
                 if r == want or r.endswith("/" + want)]
        if not found:
            return None
        rel = next((r for r in found if r in self.preferred), found[0])
        return self.role(rel), self.root / rel, rel


def _snippet(path: Path, start: int, end: int, mark: Optional[int] = None, max_lines: int = 60) -> str:
    """Trecho numerado do arquivo; '>>' marca a linha de interesse. Trechos longos são recortados."""
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if end - start + 1 > max_lines:
        if mark:
            start, end = max(start, mark - 20), min(end, mark + 10)
        else:
            end = start + max_lines - 1
    end = min(end, len(text))
    return "\n".join(f"{'>>' if n == mark else '  '} {n:4d}  {text[n - 1]}" for n in range(start, end + 1))


def _line_text(path: Path, line: int) -> str:
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return text[line - 1].strip() if 1 <= line <= len(text) else ""


def build_trace(failures: dict[str, Optional[dict]], tree: JavaTree,
                src_files: list[dict], get_indexer: Callable) -> list[dict]:
    """Para cada teste de gatilho, monta o caminho do teste até o código corrigido.

    `failures` mapeia o teste à falha (de parse_failing_tests) ou None se ele não falhou.
    `chain` vem em ordem de execução (do teste até o ponto da exceção) e só inclui frames de
    arquivos do projeto (código-fonte e testes); cada frame de código-fonte indica se a
    correção alterou o método e quais linhas foram removidas/adicionadas.
    """
    indexer = get_indexer()
    cache: dict[Path, list[MethodInfo]] = {}

    def methods_of(p: Path) -> list[MethodInfo]:
        if p not in cache:
            cache[p] = indexer.index(p)
        return cache[p]

    def hunks_for(rel: str) -> list[dict]:
        return next((f["hunks"] for f in src_files if f["path"] == rel), [])

    out = []
    for test, fail in failures.items():
        test_cls, _, test_name = test.partition("#")
        # 'metodo(String)[1]' -> 'metodo'
        test_name = re.split(r"[(\[]", test_name)[0].strip()
        entry: dict = {
            "test": test,
            "failed_on_buggy": fail is not None,
            "exception": fail["exception"] if fail else None,
            "message": fail["message"] if fail else None,
            "caused_by": fail["caused_by"] if fail else [],
            "test_code": None, "failing_test_line": None, "chain": [],
            "fix_frames": [],
        }
        loc = tree.find(test_cls)
        if loc:
            # Nomes de exibição (JUnit 5, Gradle) não são o nome do método: usa o frame mais
            # externo da pilha que está na classe do teste.
            if not any(m.name == test_name for m in methods_of(loc[1])):
                own = [fr for fr in (fail["frames"] if fail else [])
                       if fr["class"].split("$")[0] == test_cls.split("$")[0]]
                if own:
                    name = own[-1]["method"]
                    test_name = name.split("$")[1] if name.startswith("lambda$") else name
            for m in methods_of(loc[1]):
                if m.name == test_name and m.kind == "method":
                    entry["test_code"] = {"file": loc[2], "start_line": m.start, "end_line": m.end,
                                          "source": _snippet(loc[1], m.start, m.end)}
                    break
        chain = []
        for idx, fr in enumerate(fail["frames"] if fail else []):
            found = tree.find(fr["class"])
            if not found:
                continue  # frame de JUnit, build ou JDK
            role, path, rel = found
            ln = fr["line"]
            inside = [m for m in methods_of(path) if m.start <= ln <= m.end]
            m = min(inside, key=lambda x: x.end - x.start) if inside else None
            item = {
                "stack_index": idx, "role": role, "file": rel, "line": ln,
                "class": m.cls if m else fr["class"],
                "method": m.name if m else fr["method"],
                "signature": m.signature if m else fr["method"],
                "line_text": _line_text(path, ln),
                "method_range": [m.start, m.end] if m else None,
                "snippet": _snippet(path, m.start, m.end, ln) if m else None,
                "touched_by_fix": None, "fix_hunks": [],
            }
            if role == "source" and m:
                hs = []
                for h in hunks_for(rel):
                    if h["old_count"]:
                        touched = h["old_start"] <= m.end and h["old_start"] + h["old_count"] - 1 >= m.start
                    else:  # inserção pura depois de old_start: não vale a que vem após o '}'
                        touched = m.start <= h["old_start"] < m.end
                    if touched:
                        hs.append({"old_start": h["old_start"], "new_start": h["new_start"],
                                   "removed": h["removed"], "added": h["added"]})
                item["touched_by_fix"] = bool(hs)
                item["fix_hunks"] = hs
                item["failing_line_removed_by_fix"] = any(r["line"] == ln for h in hs for r in h["removed"])
            chain.append(item)
        # frame do próprio método de teste (o teste que "quebra")
        for it in chain:
            if it["role"] == "test" and it["method"] == test_name:
                entry["failing_test_line"] = {"file": it["file"], "line": it["line"], "text": it["line_text"]}
                break
        entry["fix_frames"] = [f"{c['class']}.{c['signature']}" for c in chain if c["touched_by_fix"]]
        entry["chain"] = list(reversed(chain))  # ordem de execução
        out.append(entry)
    return out


def render_trace_markdown(data: dict) -> str:
    """Relatório legível do rastro: teste, linha que falha, pilha com código e correção."""
    L: list[str] = [f"# Rastro do bug {data.get('bug_id', '')}", ""]
    for t in data.get("trace") or []:
        L += [f"## Teste `{t['test']}`", ""]
        if not t["failed_on_buggy"]:
            L += ["O teste **não falhou** na versão buggy; não há pilha de chamadas.", ""]
        else:
            L += [f"**Exceção:** `{t['exception']}`", ""]
            if t["message"]:
                L += [f"**Mensagem:** {t['message']}", ""]
        tc = t.get("test_code")
        if tc:
            L += [f"### Código do teste (`{tc['file']}`, linhas {tc['start_line']}-{tc['end_line']})", "",
                  "```java", tc["source"], "```", ""]
        fl = t.get("failing_test_line")
        if fl:
            L += ["### Linha do teste que quebra", "",
                  f"`{fl['file']}:{fl['line']}`", "", "```java", fl["text"], "```", ""]
        if t["chain"]:
            L += ["### Pilha de chamadas (em ordem de execução, do teste até a exceção)", ""]
            for n, c in enumerate(t["chain"], 1):
                role = "teste" if c["role"] == "test" else "código-fonte"
                flag = ""
                if c["touched_by_fix"]:
                    flag = " — **alterado pela correção**"
                L += [f"{n}. **{role}** `{c['class']}.{c['signature']}` em `{c['file']}:{c['line']}`{flag}", "",
                      f"   Linha: `{c['line_text']}`", ""]
                if c["snippet"]:
                    L += ["```java", c["snippet"], "```", ""]
        fixed = [c for c in t["chain"] if c["touched_by_fix"]]
        if fixed:
            L += ["### Correção nos métodos da pilha", ""]
            for c in fixed:
                L += [f"**`{c['class']}.{c['signature']}`** (`{c['file']}`)", ""]
                if c.get("failing_line_removed_by_fix"):
                    L += ["A linha da pilha neste método é removida/reescrita pela correção.", ""]
                for h in c["fix_hunks"]:
                    L += ["```diff"]
                    L += [f"-{r['line']:>5}  {r['text']}" for r in h["removed"]]
                    L += [f"+{a['line']:>5}  {a['text']}" for a in h["added"]]
                    L += ["```", ""]
        elif t["failed_on_buggy"]:
            L += ["### Correção", "",
                  "Nenhum método da pilha é alterado pela correção; ela está em outro ponto "
                  "(veja `changes` e `affected_methods` no JSON).", ""]
    return "\n".join(L)


def print_trace_summary(data: dict) -> None:
    """Resumo do rastro no terminal."""
    traces = data.get("trace")
    if not traces:
        return
    log("=== RASTRO DOS TESTES DE GATILHO ===")
    for t in traces:
        log(f"  Teste: {t['test']}")
        if not t["failed_on_buggy"]:
            log("    não falhou na versão buggy")
            continue
        log(f"    Exceção: {t['exception']}" + (f": {t['message']}" if t["message"] else ""))
        fl = t.get("failing_test_line")
        if fl:
            log(f"    Linha que quebra: {fl['file']}:{fl['line']}  ->  {fl['text']}")
        log("    Pilha (ordem de execução):")
        for c in t["chain"]:
            mark = "  [alterado pela correção]" if c["touched_by_fix"] else ""
            log(f"      {c['class']}.{c['signature']} ({c['file']}:{c['line']}){mark}")


# --------------------------------------------------------------------------- #
# Modo independente: análise AST em projeto real (sem buggy/fixed)
# --------------------------------------------------------------------------- #
def _method_to_dict(method: MethodInfo, file_path: Path, project_root: Path, line: int) -> dict:
    try:
        rel = file_path.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:
        rel = str(file_path.resolve())
    return {
        "file": rel,
        "class": method.cls,
        "method": method.name,
        "signature": method.signature,
        "kind": method.kind,
        "visibility": method.visibility,
        "start_line": method.start,
        "end_line": method.end,
        "evidence": {"type": "source_line", "line": line},
    }


def identify_method_at_line(source_file: Path, line_number: int, project_root: Path) -> Optional[dict]:
    """Localiza o método mais interno que contém uma linha, sem comparar versões."""
    if not source_file.is_file():
        raise GitBugError(f"Arquivo Java não encontrado: {source_file}")
    if line_number < 1:
        raise GitBugError("O número da linha deve ser maior ou igual a 1.")
    methods = make_indexer().index(source_file)
    candidates = [m for m in methods if m.start <= line_number <= m.end]
    if not candidates:
        return None
    method = min(candidates, key=lambda m: m.end - m.start)
    return _method_to_dict(method, source_file, project_root, line_number)


def analyze_real_project(project_path: str, source_file: Optional[str] = None,
                         line_number: Optional[int] = None,
                         stack_trace_path: Optional[str] = None) -> dict:
    """Analisa stack trace ou arquivo/linha em código Java atual; não requer GitBug-Java."""
    root = Path(project_path).expanduser().resolve()
    if not root.is_dir():
        raise GitBugError(f"Pasta do projeto não encontrada: {root}")
    if bool(source_file) != (line_number is not None):
        raise GitBugError("Use --source-file e --line juntos.")
    if not stack_trace_path and not source_file:
        raise GitBugError("No modo projeto real, informe --source-file/--line ou --stack-trace.")
    if stack_trace_path and source_file:
        raise GitBugError("Escolha uma evidência: --stack-trace ou --source-file/--line, não ambas.")

    java_files = list(root.rglob("*.java"))
    # Ignora diretórios normalmente gerados, para reduzir falsos candidatos e custo.
    ignored = {".git", ".gradle", ".idea", "build", "target", "out", "node_modules"}
    java_files = [p for p in java_files if not any(part in ignored for part in p.relative_to(root).parts)]
    if not java_files:
        raise GitBugError(f"Nenhum arquivo .java encontrado em {root}")

    focal = None
    candidates = []
    evidence = None
    if source_file:
        given = Path(source_file).expanduser()
        file_path = (root / given).resolve() if not given.is_absolute() else given.resolve()
        try:
            file_path.relative_to(root)
        except ValueError:
            raise GitBugError("--source-file deve apontar para um arquivo dentro de --project-path.")
        focal = identify_method_at_line(file_path, int(line_number), root)
        evidence = {"type": "source_line", "file": str(file_path.relative_to(root)), "line": int(line_number)}
        if focal:
            candidates = [focal]
    else:
        trace_path = Path(stack_trace_path).expanduser().resolve()
        if not trace_path.is_file():
            raise GitBugError(f"Arquivo de stack trace não encontrado: {trace_path}")
        trace_text = trace_path.read_text(encoding="utf-8", errors="replace")
        frames = []
        for frame_index, line in enumerate(trace_text.splitlines()):
            match = FRAME_RE.search(line)
            if match:
                frames.append({"class": match.group(1), "method": match.group(2),
                               "file": match.group(3), "line": int(match.group(4)),
                               "frame_index": frame_index, "raw": line.strip()})
        evidence = {"type": "stack_trace", "file": str(trace_path), "frames_found": len(frames)}
        indexed = {}
        indexer = make_indexer()
        for java_file in java_files:
            try:
                indexed[java_file] = indexer.index(java_file)
            except (OSError, UnicodeError):
                continue
        for frame in frames:
            matching_files = [p for p in indexed if p.name == frame["file"]]
            if not matching_files:
                continue
            # Prefere a classe exata do frame quando houver arquivos homônimos.
            exact = [p for p in matching_files if any(
                m.cls == frame["class"] or m.cls.endswith("." + frame["class"])
                for m in indexed[p]
            )]
            if exact:
                matching_files = exact
            frame_candidates = []
            for path in matching_files:
                methods = [m for m in indexed[path] if m.start <= frame["line"] <= m.end]
                if not methods:
                    continue
                method = min(methods, key=lambda m: m.end - m.start)
                item = _method_to_dict(method, path, root, frame["line"])
                item["evidence"].update({"type": "stack_trace", "frame": frame["raw"],
                                         "frame_index": frame["frame_index"]})
                frame_candidates.append(item)
            if frame_candidates:
                candidates.extend(frame_candidates)
                # Heurística explícita: primeiro frame que pertence ao projeto e contém um método.
                focal = frame_candidates[0]
                break

    status = "candidate_found" if focal else "not_found"
    if focal and evidence and evidence["type"] == "stack_trace":
        reason = "primeiro frame do stack trace mapeado para um método do projeto"
    elif focal:
        reason = "método que contém a linha informada"
    else:
        reason = "nenhuma evidência fornecida pôde ser associada a um método Java do projeto"
    return {
        "schema_version": SCHEMA_VERSION,
        "analysis_mode": "real_project_ast",
        "project_path": str(root),
        "evidence": evidence,
        "status": status,
        "focal_method_candidate": focal,
        "candidates": candidates,
        "selection_reason": reason,
        "limitations": [
            "O método retornado é um candidato baseado na evidência, não uma confirmação causal do defeito.",
            "Sem stack trace, linha de falha, teste ou outra evidência, a AST sozinha não determina o método focal."
        ],
        "provenance": {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                       "tree_sitter": True},
    }


# --------------------------------------------------------------------------- #
# Datas do relatório de bug (opcional, usa a rede)
# --------------------------------------------------------------------------- #
def fetch_report_dates(url: Optional[str]) -> dict:
    if not url:
        return {}
    api = None
    m = re.match(r"https?://([^/]+)(/jira)?/browse/([A-Z][A-Z0-9_]*-\d+)", url)
    if m:
        api = f"https://{m.group(1)}{m.group(2) or ''}/rest/api/2/issue/{m.group(3)}?fields=created,resolutiondate"
        keys = ("created", "resolutiondate")
        pick = lambda d: (d["fields"].get(keys[0]), d["fields"].get(keys[1]))
    else:
        m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/(?:issues|pull)/(\d+)", url)
        if m:
            api = f"https://api.github.com/repos/{m.group(1)}/{m.group(2)}/issues/{m.group(3)}"
            pick = lambda d: (d.get("created_at"), d.get("closed_at"))
    if not api:
        return {"note": "URL de relatório não suportada para consulta automática"}
    try:
        req = urllib.request.Request(api, headers={"User-Agent": "gitbug-bug-info", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            created, resolved = pick(json.load(r))
        return {"created": iso(parse_dt(created)), "resolved": iso(parse_dt(resolved))}
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        return {"note": f"falha ao consultar o relatório: {e}"}


# --------------------------------------------------------------------------- #
# Montagem do resultado
# --------------------------------------------------------------------------- #
def collect(args) -> dict:
    gb = GitBugJava(find_gitbug_home(args.gitbug_home), args.python)
    bug_id, bug = gb.find_bug(args.target, args.bug)
    get_indexer = functools.lru_cache(maxsize=1)(make_indexer)
    get_indexer()  # falha cedo, antes dos checkouts, se faltar tree-sitter

    buggy_rev, fixed_rev = bug["previous_commit_hash"], bug["commit_hash"]
    report_id, report_url, report_title = issue_report(bug)

    # checkouts (buggy e fixed)
    workdir = Path(args.workdir).expanduser().resolve() / bug_id
    bdir, fdir = workdir / "buggy", workdir / "fixed"
    gb.checkout(bug_id, False, bdir)
    gb.checkout(bug_id, True, fdir)

    # versões buggy/fixed (commits no repositório clonado)
    repo = Repo(str(bdir / ".git"))
    versions = {}
    for label, rev, prefix in (("buggy", buggy_rev, "previous_commit"), ("fixed", fixed_rev, "commit")):
        ci = repo.commit(rev) or {
            "commit": rev, "commit_date": iso(parse_dt(bug.get(f"{prefix}_timestamp"))),
            "message_subject": (bug.get(f"{prefix}_message") or "").split("\n")[0] or None}
        versions[label] = ci

    # diff buggy x fixed e métodos afetados
    source_paths = patch_java_files(bug.get("bug_patch"))
    src_files, src_methods, src_non = collect_changes(source_paths, bdir, fdir, get_indexer, args.with_source)
    # testes: o patch já está aplicado na árvore buggy, então compara os arquivos dos dois commits
    test_paths = [p for p in patch_java_files(bug.get("test_patch")) if p not in source_paths]
    old_tests, new_tests = workdir / "testdiff" / "old", workdir / "testdiff" / "new"
    export_commit_files(repo, buggy_rev, test_paths, old_tests)
    export_commit_files(repo, fixed_rev, test_paths, new_tests)
    test_files, test_methods, test_non = collect_changes(test_paths, old_tests, new_tests,
                                                         get_indexer, args.with_source)

    tree = JavaTree(bdir, tuple(source_paths))
    modified_classes = sorted({
        m.cls.split("$")[0]
        for f in src_files if f["status"] != "added" and (bdir / f["path"]).is_file()
        for m in get_indexer().index(bdir / f["path"])
    })

    trigger_tests = trigger_tests_of(bug)
    trigger = [t["test"] for t in trigger_tests]
    if not trigger:
        log("  aviso: os metadados não indicam testes de gatilho.")

    # execução: pilha de falha na versão buggy (base do método focal e do --trace) e --verify
    want_trace = getattr(args, "trace", False)
    failures: dict[str, Optional[dict]] = {}
    verification = None
    need_run = bool(trigger) and not args.no_run and bool(src_methods or want_trace or args.verify)
    if need_run:
        def execute(version: str, directory: Path) -> dict:
            return gb.run_tests(directory, workdir / "reports" / version, args.timeout,
                                args.rerun, args.act_cache_dir)

        on_buggy = execute("buggy", bdir)
        for t in trigger_tests:
            r = on_buggy.get((t["classname"], t["name"]))
            if r and r["status"] == "failed":
                fail = parse_stack(t["test"], r)
                t["stack_top"] = [f["raw"] for f in fail["frames"][:5]]
            else:
                fail = None
                log(f"  aviso: {t['test']} não falhou na execução local da versão buggy "
                    f"({r['status'] if r else 'não executado'}); sem pilha de chamadas.")
            failures[t["test"]] = fail
        if args.verify:
            log("  verificando reprodução na versão corrigida...")
            on_fixed = execute("fixed", fdir)
            status = lambda res, t: res.get((t["classname"], t["name"]), {}).get("status", "missing")
            sb = {t["test"]: status(on_buggy, t) for t in trigger_tests}
            sf = {t["test"]: status(on_fixed, t) for t in trigger_tests}
            verification = {
                "failing_on_buggy": [t for t in trigger if sb[t] == "failed"],
                "failing_on_fixed": [t for t in trigger if sf[t] == "failed"],
                "status_on_buggy": sb, "status_on_fixed": sf,
                # um teste ausente ou ignorado na versão corrigida não conta como aprovado
                "reproduced": all(sb[t] == "failed" and sf[t] == "passed" for t in trigger),
            }
    trace = build_trace(failures, tree, src_files, get_indexer) if (want_trace and failures) else None

    # método focal: contém uma linha da pilha de falha E foi alterado pela correção
    focal = choose_focal(src_methods, failures, tree)
    has_stack = lambda t: bool(failures.get(t) and failures[t]["frames"])
    focal_evidence = {
        "criterion": FOCAL_CRITERION,
        "stack_source": "executed" if need_run else None,
        "tests_with_stack": [t for t in trigger if has_stack(t)],
        "tests_without_stack": [t for t in trigger if not has_stack(t)],
    }
    if src_methods and not focal:
        if args.no_run:
            log("  aviso: --no-run: sem execução não há pilha de falha nem método focal.")
        else:
            log("  aviso: nenhum método alterado contém uma linha da pilha de falha dos testes de gatilho "
                "(ou a pilha não pôde ser obtida); sem método focal.")

    # informações temporais
    bd, fd = parse_dt(versions["buggy"].get("commit_date")), parse_dt(versions["fixed"].get("commit_date"))
    temporal = {
        "buggy_commit_date": versions["buggy"].get("commit_date"),
        "fixed_commit_date": versions["fixed"].get("commit_date"),
        "buggy_author_date": versions["buggy"].get("author_date"),
        "fixed_author_date": versions["fixed"].get("author_date"),
        "buggy_to_fixed_hours": delta_hours(bd, fd),
        "buggy_is_parent_of_fixed": buggy_rev in (versions["fixed"].get("parents") or []) if versions["fixed"].get("parents") else None,
        "report": None,
        "files_history": [],
    }
    report = {"id": report_id, "url": report_url, "title": report_title, "created": None, "resolved": None}
    if args.fetch_report_dates:
        dates = fetch_report_dates(report_url) if report_url else {"note": "bug sem relatório nos metadados"}
        report.update({k: v for k, v in dates.items() if k in ("created", "resolved")})
        cr, rs = parse_dt(report["created"]), parse_dt(report["resolved"])
        temporal["report"] = {"created": report["created"], "resolved": report["resolved"],
                              "report_to_resolution_days": delta_days(cr, rs),
                              "report_to_fixed_commit_days": delta_days(cr, fd),
                              **({"note": dates["note"]} if "note" in dates else {})}
    for fe in src_files:
        h = repo.file_history(buggy_rev, fe["path"]) if fe["status"] != "added" else None
        if h:
            h["path"] = fe["path"]
            last = parse_dt(h["last_change_before_buggy"]["date"])
            h["days_since_last_change_before_buggy"] = delta_days(last, bd)
            h["file_age_days_at_buggy"] = delta_days(parse_dt(h["first_commit"]["date"]), bd)
            temporal["files_history"].append(h)
    if args.method_history:
        temporal["methods_history"] = []
        for m in src_methods:
            if m["buggy"]:
                h = repo.range_history(buggy_rev, m["file"], m["buggy"]["start_line"], m["buggy"]["end_line"])
                if h:
                    h.update({"file": m["file"], "signature": m.get("previous_signature") or m["signature"],
                              "approximate": True})
                    temporal["methods_history"].append(h)

    build_tools = sorted({r.get("build_tool") for r in (bug["actions_runs"][2] or []) if r.get("build_tool")})
    return {
        "schema_version": SCHEMA_VERSION,
        "bug_id": bug_id, "project": bug["pid"], "commit_hash": fixed_rev,
        "repository": {"program": bug["repository"].split("/")[-1],
                       "url": f"https://github.com/{bug['repository']}", "vcs": "git"},
        "report": report,
        "versions": versions,
        "reproduction": {
            "commands": {
                "checkout_buggy": f"gitbug-java checkout {bug_id} <dir>",
                "checkout_fixed": f"gitbug-java checkout {bug_id} <dir> --fixed",
                "run_tests": "gitbug-java run <dir>",
            },
            "strategy": bug.get("strategy"),
            "build_tool": ", ".join(build_tools) or None,
            "trigger_tests": trigger_tests,
            "modified_classes": modified_classes,
            "verification": verification,
        },
        "changes": {
            "source_files": src_files, "test_files": test_files,
            "summary": {
                "source_files_changed": len(src_files),
                "source_lines_added": sum(f["lines_added"] for f in src_files),
                "source_lines_removed": sum(f["lines_removed"] for f in src_files),
                "test_files_changed": len(test_files),
                "methods_affected": len(src_methods),
            },
        },
        "focal_method": focal,
        "focal_methods": (focal.get("focal_methods", [focal]) if focal else []),
        "focal_evidence": focal_evidence,
        **({"trace": trace} if trace is not None else {}),
        "affected_methods": src_methods + ([{**m, "in_tests": True} for m in test_methods] if test_methods else []),
        "non_method_changes": src_non + test_non,
        "temporal": temporal,
        "provenance": {
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "schema_version": SCHEMA_VERSION,
            "gitbug_home": str(gb.home), "gitbug_commit": gb.commit(),
            "workdir": str(workdir),
        },
    }


def format_date_for_terminal(value: Optional[str]) -> str:
    """Converte uma data ISO para formato legível sem descartar o fuso horário."""
    if not value:
        return "não disponível"
    parsed = parse_dt(value)
    if parsed is None:
        return str(value)
    rendered = parsed.strftime("%d/%m/%Y %H:%M:%S")
    if parsed.tzinfo is not None:
        offset = parsed.strftime("%z")
        if offset == "+0000":
            rendered += " UTC"
        elif offset:
            rendered += f" UTC{offset[:3]}:{offset[3:]}"
    return rendered


def print_temporal_summary(data: dict) -> None:
    """Exibe no terminal as datas já coletadas e salvas no relatório JSON."""
    temporal = data.get("temporal")
    if not isinstance(temporal, dict):
        return

    log("=== INFORMAÇÕES TEMPORAIS ===")
    log(f"  Commit com bug:       {format_date_for_terminal(temporal.get('buggy_commit_date'))}")
    log(f"  Commit corrigido:     {format_date_for_terminal(temporal.get('fixed_commit_date'))}")

    interval = temporal.get("buggy_to_fixed_hours")
    if interval is None and temporal.get("buggy_to_fixed_days") is not None:
        interval = round(temporal["buggy_to_fixed_days"] * 24, 4)
    if interval is not None:
        log(f"  Intervalo entre commits: {interval} hora(s)")
    report = temporal.get("report")
    if isinstance(report, dict):
        log("  Relatório do bug:")
        log(f"    Criado:     {format_date_for_terminal(report.get('created'))}")
        log(f"    Resolvido:  {format_date_for_terminal(report.get('resolved'))}")
        if report.get("report_to_resolution_days") is not None:
            log(f"    Da criação à resolução: {report['report_to_resolution_days']} dia(s)")
        if report.get("report_to_fixed_commit_days") is not None:
            log(f"    Da criação ao commit corrigido: {report['report_to_fixed_commit_days']} dia(s)")
        if report.get("note"):
            log(f"    Observação: {report['note']}")
    elif data.get("report"):
        report_meta = data["report"]
        if report_meta.get("created") or report_meta.get("resolved"):
            log("  Relatório do bug:")
            log(f"    Criado:     {format_date_for_terminal(report_meta.get('created'))}")
            log(f"    Resolvido:  {format_date_for_terminal(report_meta.get('resolved'))}")

    method_histories = temporal.get("methods_history") or []
    if method_histories:
        log("  Histórico dos métodos (aproximado):")
        for item in method_histories:
            log(f"    Método: {item.get('signature', '(assinatura não informada)')} ({item.get('file', '')})")
            first = item.get("introduced_or_first_seen") or {}
            last = item.get("last_change_before_buggy") or {}
            log(f"      Primeiro registro/introdução identificada: {format_date_for_terminal(first.get('date'))}")
            log(f"      Última alteração antes do bug: {format_date_for_terminal(last.get('date'))}")
            if item.get("commits_touching_range") is not None:
                log(f"      Commits que tocaram o trecho: {item['commits_touching_range']}")


def write_csv(data: dict, destination: Path) -> None:
    """Exporta um resumo tabular: uma linha para cada método afetado."""
    focal_methods = data.get("focal_methods") or ([data["focal_method"]] if data.get("focal_method") else [])
    focal_keys = {
        (m.get("class"), m.get("signature"), m.get("file"))
        for m in focal_methods
    }
    affected = data.get("affected_methods") or []
    trigger_tests = data.get("reproduction", {}).get("trigger_tests", [])
    test_names = [t.get("test", "") for t in trigger_tests if t.get("test")]
    temporal = data.get("temporal") or {}
    report = data.get("report") or {}
    verification = data.get("reproduction", {}).get("verification") or {}
    summary = data.get("changes", {}).get("summary", {})

    columns = [
        "bug_id", "project", "commit_hash", "method_class", "method_name",
        "method_signature", "file", "change_type", "method_kind", "in_tests",
        "is_focal", "focal_methods", "trigger_tests", "source_files_changed",
        "source_lines_added", "source_lines_removed", "methods_affected",
        "buggy_commit_date", "fixed_commit_date", "interval_commits_hours",
        "report_created", "report_resolved", "verification_reproduced",
    ]

    rows = affected if affected else [None]
    with destination.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for method in rows:
            method = method or {}
            key = (method.get("class"), method.get("signature"), method.get("file"))
            writer.writerow({
                "bug_id": data.get("bug_id", ""),
                "project": data.get("project", ""),
                "commit_hash": data.get("commit_hash", ""),
                "method_class": method.get("class", ""),
                "method_name": method.get("method", ""),
                "method_signature": method.get("signature", ""),
                "file": method.get("file", ""),
                "change_type": method.get("change_type", ""),
                "method_kind": method.get("kind", ""),
                "in_tests": method.get("in_tests", False),
                "is_focal": key in focal_keys if method else False,
                "focal_methods": " | ".join(
                    f"{m.get('class', '')}.{m.get('signature', '')}" for m in focal_methods
                ),
                "trigger_tests": " | ".join(test_names),
                "source_files_changed": summary.get("source_files_changed", ""),
                "source_lines_added": summary.get("source_lines_added", ""),
                "source_lines_removed": summary.get("source_lines_removed", ""),
                "methods_affected": summary.get("methods_affected", ""),
                "buggy_commit_date": temporal.get("buggy_commit_date", ""),
                "fixed_commit_date": temporal.get("fixed_commit_date", ""),
                "interval_commits_hours": temporal.get("buggy_to_fixed_hours", ""),
                "report_created": report.get("created", ""),
                "report_resolved": report.get("resolved", ""),
                "verification_reproduced": verification.get("reproduced", ""),
            })


def summary_row(data: dict) -> dict:
    """Monta a linha do CSV resumido: hashes dos commits e métodos focais.

    Métodos focais e flags (1 = público, 0 = não) são separados por vírgula, na mesma ordem.
    """
    versions = data.get("versions") or {}
    buggy = versions.get("buggy") or {}
    fixed = versions.get("fixed") or {}
    focal_methods = data.get("focal_methods") or []
    if not focal_methods and data.get("focal_method"):
        focal = data["focal_method"]
        focal_methods = focal.get("focal_methods", [focal])

    # Remove duplicatas preservando a ordem; um método é identificado por classe e assinatura.
    focal_names = []
    focal_public = []  # 1 (público) ou 0, um por método focal, na mesma ordem de focal_names
    seen = set()
    for method in focal_methods:
        class_name = method.get("class") or ""
        signature = method.get("signature") or method.get("method") or ""
        name = f"{class_name}.{signature}" if class_name else signature
        if name and name not in seen:
            seen.add(name)
            focal_names.append(name)
            vis = method.get("visibility")
            focal_public.append("" if vis is None else str(int(vis == "public")))

    temporal = data.get("temporal") or {}
    return {
        "project": data.get("project", ""),
        "bug_id": data.get("bug_id", ""),
        "buggy_commit": buggy.get("commit", ""),
        "buggy_commit_date": temporal.get("buggy_commit_date", ""),
        "fixed_commit": fixed.get("commit", ""),
        "fixed_commit_date": temporal.get("fixed_commit_date", ""),
        "focal_methods": ",".join(focal_names),
        "focal_is_public": ",".join(focal_public),
    }


def write_table(handle, row: dict) -> None:
    """Escreve uma tabela (cabeçalho e linha de um bug) no arquivo aberto."""
    writer = csv.DictWriter(handle, fieldnames=list(row))
    writer.writeheader()
    writer.writerow(row)


def write_summary_csv(data: dict, destination: Path) -> None:
    """Exporta o CSV resumido de um bug."""
    with destination.open("w", newline="", encoding="utf-8-sig") as handle:
        write_table(handle, summary_row(data))


# --------------------------------------------------------------------------- #
# Sorteio de projetos e bugs (--draw)
# --------------------------------------------------------------------------- #
N_PROJECTS = 5
N_BUGS = 20


def list_bugs(bugs: dict[str, dict]) -> dict[str, list[str]]:
    """Devolve {projeto: [ids dos bugs]} a partir dos metadados."""
    projects: dict[str, list[str]] = {}
    for bid, bug in bugs.items():
        projects.setdefault(bug["pid"], []).append(bid)
    return {p: sorted(ids) for p, ids in sorted(projects.items())}


def draw_bugs(projects: dict[str, list[str]], seed: int, n_projects: int = N_PROJECTS,
              n_bugs: int = N_BUGS, min_bugs: int = 1) -> dict[str, list[str]]:
    """Sorteia projetos (com pelo menos `min_bugs` bugs) e até `n_bugs` bugs de cada, sem repetição.

    No GitBug-Java poucos projetos têm 20 bugs: de um projeto menor entram todos os seus bugs.
    """
    eligible = sorted(p for p, ids in projects.items() if len(ids) >= min_bugs)
    if len(eligible) < n_projects:
        raise GitBugError(f"Só {len(eligible)} projeto(s) têm {min_bugs} ou mais bugs; "
                          f"são necessários {n_projects}.")
    rng = random.Random(seed)
    chosen = rng.sample(eligible, n_projects)
    return {p: sorted(rng.sample(sorted(projects[p]), min(n_bugs, len(projects[p])))) for p in chosen}


def run_draw(args) -> int:
    """Sorteia os bugs, coleta cada um e grava um único CSV: um só cabeçalho e uma linha por bug."""
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(2**32)
    gb = GitBugJava(find_gitbug_home(args.gitbug_home), args.python)
    sample = draw_bugs(list_bugs(gb.bugs), seed, args.n_projects, args.n_bugs, args.min_bugs)
    log(f"semente: {seed}")
    for project, ids in sample.items():
        log(f"  {project} ({len(ids)}): {', '.join(i.rsplit('-', 1)[1] for i in ids)}")
    make_indexer()  # falha cedo se faltar tree-sitter

    out = Path(args.output).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"draw_{seed}.csv"
    targets = [bid for ids in sample.values() for bid in ids]
    failures: list[str] = []
    written = 0
    writer = None
    with dest.open("w", newline="", encoding="utf-8-sig") as handle:
        for i, bug_id in enumerate(targets, 1):
            log(f"[{i}/{len(targets)}] {bug_id}")
            try:
                row = summary_row(collect(argparse.Namespace(**{**vars(args), "target": bug_id, "bug": None})))
            except Exception as e:  # um bug problemático não pode derrubar o lote
                log(f"  erro: {e}")
                failures.append(bug_id)
                continue
            if writer is None:  # cabeçalho uma única vez, na primeira linha
                writer = csv.DictWriter(handle, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
            handle.flush()  # preserva o que já foi coletado se a execução for interrompida
            written += 1
    log(f"gravado: {dest}")
    log(f"concluído: {written} bug(s) no CSV, {len(failures)} falha(s).")
    if failures:
        log(f"  falharam: {', '.join(failures)}")
    return 1 if failures else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Coleta informações de um bug do GitBug-Java.")
    ap.add_argument("target", nargs="?", help="'dono-repo-hash', ou o projeto 'dono-repo' seguido do hash em 'bug'")
    ap.add_argument("bug", nargs="?", help="hash do commit da correção, se o primeiro argumento for só o projeto")
    ap.add_argument("--gitbug-home", help="pasta do GitBug-Java (padrão: $GITBUG_HOME ou o 'gitbug-java' do PATH)")
    ap.add_argument("--python", help="Python do ambiente do GitBug-Java (padrão: o 'python' do PATH)")
    ap.add_argument("--workdir", default="~/gitbug_work",
                    help="onde ficam os checkouts e relatórios (padrão: ~/gitbug_work)")
    ap.add_argument("--no-run", action="store_true", help="não executa testes (sem pilha e sem método focal)")
    ap.add_argument("--rerun", action="store_true", help="executa de novo, ignorando relatórios já coletados")
    ap.add_argument("--timeout", type=int, default=0, help="limite por workflow, em minutos (0 = sem limite)")
    ap.add_argument("--act-cache-dir", help="cache do act (padrão: o do GitBug-Java)")
    ap.add_argument("--output", default=".", help="pasta de saída do JSON (padrão: .)")
    ap.add_argument("--verify", action="store_true", help="executa buggy e fixed e confere os testes de gatilho")
    ap.add_argument("--with-source", action="store_true", help="inclui o código-fonte de cada método afetado")
    ap.add_argument("--fetch-report-dates", action="store_true", help="consulta datas do relatório (JIRA/GitHub)")
    ap.add_argument("--method-history", action="store_true", help="histórico git por método (aproximado)")
    ap.add_argument("--stdout", action="store_true", help="imprime o JSON no stdout em vez de gravar arquivo")
    ap.add_argument("--csv", action="store_true", help="gera um CSV resumido (uma linha por bug) junto com o JSON")
    ap.add_argument("--trace", action="store_true",
                    help="gera o rastro: código do teste, linha que falha, pilha com código e correção (<bug>_trace.md)")
    ap.add_argument("--project-path", help="modo projeto real: raiz do projeto, sem exigir GitBug-Java")
    ap.add_argument("--source-file", help="arquivo Java relativo à raiz (usar com --line)")
    ap.add_argument("--line", type=int, help="número da linha que aparece na evidência de falha")
    ap.add_argument("--stack-trace", help="arquivo de texto com stack trace Java")
    ap.add_argument("--draw", action="store_true",
                    help="sorteia projetos e bugs e grava um único CSV (usar com --csv)")
    ap.add_argument("--n-projects", type=int, default=N_PROJECTS, help="com --draw: projetos sorteados (padrão: 5)")
    ap.add_argument("--n-bugs", type=int, default=N_BUGS, help="com --draw: máximo de bugs por projeto (padrão: 20)")
    ap.add_argument("--min-bugs", type=int, default=1,
                    help="com --draw: só sorteia projetos com pelo menos esta quantidade de bugs (padrão: 1)")
    ap.add_argument("--seed", type=int, help="com --draw: repete um sorteio anterior (opcional)")
    args = ap.parse_args(argv)
    if args.no_run and (args.verify or args.trace or args.rerun):
        ap.error("--no-run não pode ser usado com --verify, --trace ou --rerun.")
    if min(args.n_projects, args.n_bugs, args.min_bugs) < 1:
        ap.error("--n-projects, --n-bugs e --min-bugs devem ser maiores que zero.")
    if args.draw:
        if not args.csv:
            ap.error("--draw deve ser usado com --csv.")
        if args.target or args.bug or args.project_path or args.source_file or args.line is not None \
                or args.stack_trace or args.stdout or args.trace:
            ap.error("--draw não aceita alvo, --stdout, --trace nem as opções do modo projeto real.")
    elif args.seed is not None:
        ap.error("--seed só pode ser usado com --draw.")
    try:
        if args.draw:
            return run_draw(args)
        if args.project_path:
            if args.target or args.bug:
                raise GitBugError("No modo --project-path, não informe um alvo do GitBug-Java.")
            data = analyze_real_project(args.project_path, args.source_file, args.line, args.stack_trace)
        else:
            if not args.target:
                raise GitBugError("Informe um bug do GitBug-Java (ex.: jhy-jsoup-29be991198d3) ou use --project-path para um projeto real.")
            if args.source_file or args.line is not None or args.stack_trace:
                raise GitBugError("--source-file, --line e --stack-trace só podem ser usados com --project-path.")
            data = collect(args)
    except (GitBugError, OSError) as e:
        log(f"erro: {e}")
        return 1
    text = json.dumps(data, indent=2, ensure_ascii=False)
    out = Path(args.output).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    output_name = f"{data['bug_id']}.json" if data.get("bug_id") else "analise_projeto.json"
    dest = out / output_name
    if args.stdout:
        print(text)
    else:
        dest.write_text(text, encoding="utf-8")
        log(f"gravado: {dest}")
    if args.csv:
        csv_name = f"{data['bug_id']}.csv" if data.get("bug_id") else "analise_projeto.csv"
        csv_dest = out / csv_name
        write_summary_csv(data, csv_dest)
        log(f"gravado (CSV resumido): {csv_dest}")
    if args.trace and data.get("trace") is not None and data.get("bug_id"):
        trace_md = out / f"{data['bug_id']}_trace.md"
        trace_md.write_text(render_trace_markdown(data), encoding="utf-8")
        log(f"gravado (rastro do bug): {trace_md}")
    if data.get("analysis_mode") == "real_project_ast":
        fm = data.get("focal_method_candidate")
        if fm:
            log(f"candidato a método focal: {fm['class']}.{fm['signature']}")
            log(f"  arquivo/linhas: {fm['file']}:{fm['start_line']}-{fm['end_line']}")
        else:
            log("nenhum método pôde ser associado à evidência fornecida")
        log(f"critério: {data['selection_reason']}")
    else:
        s = data["changes"]["summary"]
        log(f"resumo: {s['source_files_changed']} arquivo(s), +{s['source_lines_added']}/-{s['source_lines_removed']} linhas, "
            f"{s['methods_affected']} método(s) afetado(s)")

        # Testes de gatilho: falham antes da correção e passam depois.
        trigger_tests = data.get("reproduction", {}).get("trigger_tests", [])
        verification = data.get("reproduction", {}).get("verification") or {}
        failing_buggy = set(verification.get("failing_on_buggy", []))
        failing_fixed = set(verification.get("failing_on_fixed", []))
        if trigger_tests:
            log(f"testes que reproduzem a falha ({len(trigger_tests)}):")
            for test in trigger_tests:
                name = test.get("test", "teste desconhecido")
                detail = ""
                if verification:
                    if name in failing_buggy and verification["status_on_fixed"].get(name) == "passed":
                        detail = " [falha no buggy; passa no fixed]"
                    elif name in failing_buggy and name in failing_fixed:
                        detail = " [falha no buggy e no fixed]"
                    elif name not in failing_buggy and name in failing_fixed:
                        detail = " [passa no buggy; falha no fixed]"
                    else:
                        detail = " [não falhou na verificação]"
                    sb = verification["status_on_buggy"].get(name)
                    sf = verification["status_on_fixed"].get(name)
                    detail += f" (buggy: {sb}; fixed: {sf})"
                log(f"  - {name}{detail}")
        else:
            log("testes que reproduzem a falha: nenhum teste de gatilho encontrado")

        fm = data.get("focal_method")
        if fm:
            focal_methods = data.get("focal_methods") or [fm]
            if len(focal_methods) == 1:
                log(f"método focal: {focal_methods[0]['class']}.{focal_methods[0]['signature']}")
            else:
                log(f"métodos focais ({len(focal_methods)}):")
                for candidate in focal_methods:
                    log(f"  - {candidate['class']}.{candidate['signature']}")
        else:
            log("método focal: nenhum método alterado contém uma linha da pilha de falha dos testes de gatilho")
        affected_methods = data.get("affected_methods", [])
        log(f"métodos afetados ({len(affected_methods)}):")
        for m in affected_methods:
            log(f"  - {m['class']}.{m['signature']}")
        if data["reproduction"]["verification"]:
            ok = data["reproduction"]["verification"]["reproduced"]
            log(f"bug reproduzido: {'sim' if ok else 'não'}")
        print_trace_summary(data)
        print_temporal_summary(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())