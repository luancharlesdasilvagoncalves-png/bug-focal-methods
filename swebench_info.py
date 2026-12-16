#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
swebench_info.py - coleta, de forma automática, as informações de uma instância (bug) do SWE-bench.

Uso:
    python swebench_info.py --draw --csv                     # sorteia bugs, um único CSV
    python swebench_info.py astropy__astropy-12907
    python swebench_info.py astropy__astropy-12907 --csv
    python swebench_info.py astropy__astropy-12907 --trace
    python swebench_info.py astropy__astropy-12907 --output ./dados --verify --with-source
    python swebench_info.py astropy__astropy-12907 --fetch-report-dates --method-history
    python swebench_info.py astropy__astropy-12907 --no-run    # sem Docker: sem pilha e sem método focal
    python swebench_info.py django__django-11099 --dataset SWE-bench/SWE-bench_Verified
    python swebench_info.py django__django-11099 --dataset ./minhas_instancias.jsonl
    python swebench_info.py --project-path ./meu-projeto --source-file pkg/modulo.py --line 42
    python swebench_info.py --project-path ./meu-projeto --stack-trace erro.log

Entrada : id da instância (ex.: astropy__astropy-12907) em um dataset do SWE-bench, ou uma pasta de
          projeto e evidência de falha (modo projeto real).
Saída   : JSON com os metadados da instância; com --csv, gera também um CSV resumido
          (<instância>.csv), com uma linha por bug.

Requisitos:
    - Python 3.9+ e git
    - pip install swebench datasets   (swebench >= 5: carrega o dataset e executa o harness oficial)
    - Docker em execução, máquina x86_64 (as imagens do SWE-bench são baixadas do Docker Hub e são
      grandes); não é necessário com --no-run
    - acesso à internet para o GitHub (clone parcial do repositório e, opcionalmente, a API; defina
      GITHUB_TOKEN para evitar o limite de 60 requisições/hora)
    - modo projeto real: só Python e git; requer --project-path e --source-file/--line ou --stack-trace.
    A AST vem do módulo `ast` da biblioteca padrão (não há dependências extras para isso).
    Só instâncias em Python (SWE-bench, _Lite, _Verified). Multilingual/Multimodal não são suportados.

O que o SWE-bench fornece (e o que não):
    Cada instância tem repo, base_commit, patch (a correção, sem testes), test_patch, FAIL_TO_PASS,
    PASS_TO_PASS e problem_statement. Não há commit da correção: a versão buggy é o base_commit com o
    test_patch aplicado; a versão fixed é a buggy com o patch aplicado. O commit/data de integração
    do PR (merge_commit_sha, merged_at) vem da API do GitHub (desligue com --no-github).

Testes de gatilho:
    Os testes FAIL_TO_PASS: falham na versão buggy e passam na corrigida.

Pilha de falha:
    O SWE-bench não guarda tracebacks. O script executa os testes da instância com o harness oficial
    (swebench.harness.run_evaluation.run_instance) na versão buggy, sem aplicar o patch, e lê os
    tracebacks do log (pytest, unittest do Django e bin/test do SymPy). Com --verify, executa também
    a versão corrigida (patch aplicado). Os logs ficam em <workdir>/<instância>/runs/<versão> e são
    reaproveitados (use --rerun para executar de novo).

Método focal:
    Dois tipos de método são considerados:
      (1) o método que contém uma linha da pilha de falha de um teste de gatilho, obtida da
          execução da versão buggy;
      (2) o método de código-fonte alterado pela correção (patch).
    Um método é focal somente se cumprir os dois requisitos. Frames de testes, do runner e da
    biblioteca padrão/site-packages não contam. Métodos criados pela correção não existem na versão
    buggy e ficam de fora. A comparação é por arquivo e intervalo de linhas na versão buggy, nunca
    pelo nome do método (um método renomeado pela correção continua sendo localizado).
    Em Python, métodos e funções (inclusive aninhadas) são indexados; código de módulo e corpo de
    classe fora de funções aparece em non_method_changes. Visibilidade por convenção de nome:
    sem sublinhado ou dunder = public, _x = protected, __x = private.

Estrutura do JSON (schema_version 1.0):
    bug_id (instance_id), project (repo), commit_hash (commit da correção, se conhecido)
    repository      : {program, url, vcs}
    instance        : {dataset, split, version, environment_setup_commit, ...}
    report          : {id, url, title, created, resolved}        (datas só com --fetch-report-dates)
    versions        : {buggy: {...commit...}, fixed: {...commit...}}
    reproduction    : {commands, strategy, build_tool, trigger_tests, modified_classes, verification}
    changes         : {source_files, test_files, other_files, summary}
    focal_method    : método focal principal; focal_methods lista todos os métodos focais
    focal_evidence  : {criterion, stack_source, tests_with_stack, tests_without_stack}
    trace           : (só com --trace) por teste de gatilho: código do teste, linha que falha, pilha de
                      chamadas com trechos de código e ligação com a correção; também grava <bug>_trace.md
    affected_methods: [{file, class, method, signature, kind, visibility, change_type, buggy{...}, fixed{...}}]
    non_method_changes: linhas alteradas fora de qualquer função (imports, constantes, corpo de classe...)
    temporal        : {datas dos commits, do PR, intervalo, histórico dos arquivos (e dos métodos, opcional)}
    provenance      : {data de geração, versão do schema, versão do swebench, dataset}

Atenção: o clone do repositório é parcial (--filter=blob:none) e fica em <workdir>/repos; só os
arquivos necessários são baixados. buggy_commit = base_commit; fixed_commit = merge_commit_sha do PR.
"""
from __future__ import annotations

import argparse
import ast
import csv
import datetime as dt
import filecmp
import functools
import inspect
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

SCHEMA_VERSION = "1.0"


class SWEError(RuntimeError):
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
        raise SWEError(f"Comando falhou ({p.returncode}): {' '.join(str(c) for c in cmd)}\n{detail}")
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
# SWE-bench: dataset, repositório e execução dos testes
# --------------------------------------------------------------------------- #
START_TEST_OUTPUT = ">>>>> Start Test Output"
END_TEST_OUTPUT = ">>>>> End Test Output"
DEFAULT_DATASET = "SWE-bench/SWE-bench_Lite"


def _need_swebench(feature: str):
    try:
        import swebench  # noqa: F401
    except ImportError as e:
        raise SWEError(f"Falta o pacote swebench ({feature}). Instale: pip install swebench datasets") from e


def _as_list(value) -> list:
    """FAIL_TO_PASS e PASS_TO_PASS vêm como lista ou como string JSON, conforme a versão do dataset."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [value] if value.strip() else []
    return [str(v) for v in (value or [])]


def normalize_instance(raw: dict) -> dict:
    inst = dict(raw)
    inst["FAIL_TO_PASS"] = _as_list(inst.get("FAIL_TO_PASS"))
    inst["PASS_TO_PASS"] = _as_list(inst.get("PASS_TO_PASS"))
    for key in ("instance_id", "repo", "base_commit", "patch", "test_patch"):
        if not inst.get(key):
            raise SWEError(f"Instância sem o campo obrigatório '{key}'.")
    return inst


def load_instances(dataset: str, split: str, instance_ids: Optional[list] = None) -> list[dict]:
    """Carrega instâncias com o carregador do próprio swebench (Hugging Face ou arquivo local
    .json/.jsonl/.parquet)."""
    _need_swebench("carregar o dataset")
    try:
        from swebench.harness.utils import load_swebench_dataset
    except ImportError as e:
        raise SWEError("swebench instalado não tem swebench.harness.utils.load_swebench_dataset; "
                       "atualize: pip install -U swebench") from e
    try:
        rows = load_swebench_dataset(dataset, split, instance_ids) if instance_ids else \
            load_swebench_dataset(dataset, split)
    except Exception as e:  # erros do datasets/rede/ids inexistentes
        raise SWEError(f"Falha ao carregar o dataset '{dataset}' (split '{split}'): {e}") from e
    return [normalize_instance(r) for r in rows]


def pr_number(inst: dict) -> Optional[int]:
    m = re.search(r"-(\d+)$", inst["instance_id"])
    return int(m.group(1)) if m else None


def github_get(path: str) -> Optional[dict]:
    """GET na API do GitHub (usa $GITHUB_TOKEN, se existir). None em caso de falha."""
    headers = {"User-Agent": "swebench-bug-info", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(f"https://api.github.com{path}", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        log(f"  aviso: consulta ao GitHub falhou ({path}): {e}")
        return None


def issue_report(inst: dict) -> tuple:
    """(id, url, título) do relatório: a issue (se o dataset a informa) ou o próprio PR."""
    repo = inst["repo"]
    title = (inst.get("problem_statement") or "").strip().split("\n")[0].strip() or None
    issue_url, issue_id = inst.get("issue_url"), inst.get("issue_id")
    if not issue_url and issue_id:
        issue_url = f"https://github.com/{repo}/issues/{issue_id}"
    if issue_url:
        if not issue_id:
            m = re.search(r"/(\d+)/?$", issue_url)
            issue_id = int(m.group(1)) if m else None
        return issue_id, issue_url, title
    n = pr_number(inst)
    return n, (f"https://github.com/{repo}/pull/{n}" if n else None), title


class SWEBench:
    """Repositórios (clone parcial, só git) e execução dos testes pelo harness oficial."""

    def __init__(self, workdir: Path):
        self.workdir = workdir

    # -- repositório ------------------------------------------------------- #
    def repo_dir(self, repo: str) -> Path:
        return self.workdir / "repos" / (repo.replace("/", "__") + ".git")

    @staticmethod
    def has_commit(git_dir: Path, rev: str) -> bool:
        return run(["git", "--git-dir", git_dir, "cat-file", "-e", f"{rev}^{{commit}}"], check=False).returncode == 0

    def ensure_repo(self, repo: str, revs: list) -> Path:
        """Clone parcial bare (sem blobs; ficam sob demanda). Busca os commits que faltarem."""
        git_dir = self.repo_dir(repo)
        if not git_dir.exists():
            git_dir.parent.mkdir(parents=True, exist_ok=True)
            log(f"  clonando {repo} (parcial, só histórico)...")
            run(["git", "clone", "--bare", "--filter=blob:none", f"https://github.com/{repo}.git", git_dir])
        for rev in revs:
            if rev and not self.has_commit(git_dir, rev):
                log(f"  buscando {rev[:10]}...")
                if run(["git", "--git-dir", git_dir, "fetch", "origin", rev], check=False).returncode != 0:
                    run(["git", "--git-dir", git_dir, "fetch", "origin"], check=False)
        return git_dir

    # -- execução ---------------------------------------------------------- #
    def run_tests(self, inst: dict, version: str, base: Path, timeout_min: int, rerun: bool) -> dict:
        """Executa os testes da instância na versão 'buggy' (sem patch) ou 'fixed' (patch aplicado).

        Devolve {status: {teste: passed|failed|skipped}, output: texto da execução}.
        """
        out_dir = base / "runs" / version
        out_file = out_dir / "test_output.txt"
        if rerun:
            shutil.rmtree(out_dir, ignore_errors=True)
        if not out_file.exists():
            self._execute(inst, version, out_dir, timeout_min)
        return self._read_run(inst, out_file)

    def _execute(self, inst: dict, version: str, out_dir: Path, timeout_min: int) -> None:
        _need_swebench("executar os testes")
        try:
            import docker
            from swebench.harness.run_evaluation import run_instance
            from swebench.harness.utils import make_test_spec
        except ImportError as e:
            raise SWEError(f"Falta uma dependência para executar os testes ({e}). "
                           "Instale/atualize: pip install -U swebench docker") from e
        if "skip_patch" not in inspect.signature(run_instance).parameters:
            raise SWEError("Este swebench é antigo (sem run_instance(skip_patch=...)). Atualize: pip install -U 'swebench>=5'")
        try:
            client = docker.from_env()
            client.ping()
        except Exception as e:
            raise SWEError(f"Docker não está acessível: {e}") from e

        instance_id = inst["instance_id"]
        spec = make_test_spec(inst)
        fixed = version == "fixed"
        pred = {"instance_id": instance_id, "model_name_or_path": "gold" if fixed else "buggy",
                "model_patch": inst["patch"] if fixed else ""}
        run_id = f"info_{version}_{int(time.time())}"
        harness_cwd = out_dir.parent.parent / "harness"
        harness_cwd.mkdir(parents=True, exist_ok=True)
        log(f"  executando os testes ({version}) no Docker; pode demorar...")
        old = os.getcwd()
        os.chdir(harness_cwd)  # o harness grava em ./logs/evaluation (caminho relativo)
        try:
            run_instance(spec, pred, client, run_id, timeout=(timeout_min * 60 if timeout_min else None),
                         skip_patch=not fixed)
        except Exception as e:
            raise SWEError(f"O harness falhou em {instance_id} ({version}): {e}") from e
        finally:
            os.chdir(old)
        produced = harness_cwd / "logs" / "evaluation" / run_id / pred["model_name_or_path"] / instance_id
        log_file = produced / "test_output.txt"
        if not log_file.is_file():
            detail = ""
            if (produced / "run_instance.log").is_file():
                detail = "\n" + (produced / "run_instance.log").read_text(errors="replace")[-1200:]
            raise SWEError(f"O harness não gerou test_output.txt para {instance_id} ({version}).{detail}")
        out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(log_file, out_dir / "test_output.txt")
        for extra in ("run_instance.log", "eval.sh", "patch.diff"):
            if (produced / extra).is_file():
                shutil.copy2(produced / extra, out_dir / extra)

    @staticmethod
    def _read_run(inst: dict, out_file: Path) -> dict:
        text = out_file.read_text(encoding="utf-8", errors="replace")
        from swebench.harness.utils import make_test_spec
        from swebench.harness.grading import get_logs_eval
        status_map, found = get_logs_eval(make_test_spec(inst), str(out_file))
        if not found:
            raise SWEError(f"Execução inválida (patch de teste não aplicado, erro ou tempo esgotado): {out_file}")
        return {"status": {t: normalize_status(s) for t, s in status_map.items()},
                "output": slice_test_output(text)}


def normalize_status(status: str) -> str:
    return {"PASSED": "passed", "XFAIL": "passed", "FAILED": "failed", "ERROR": "failed",
            "SKIPPED": "skipped"}.get(str(status).upper(), "failed")


def slice_test_output(text: str) -> str:
    if START_TEST_OUTPUT in text:
        text = text.split(START_TEST_OUTPUT, 1)[1]
    return text.split(END_TEST_OUTPUT, 1)[0]


def status_of(statuses: dict, test: str) -> str:
    """Status de um teste no mapa; aceita o id exato ou, no Django, com sufixo (subtestes)."""
    if test in statuses:
        return statuses[test]
    for key, value in statuses.items():
        if key.startswith(test + " ") or test.startswith(key + " "):
            return value
    return "missing"


def trigger_tests_of(inst: dict) -> list[dict]:
    return [{"test": t, "kind": "FAIL_TO_PASS"} for t in inst["FAIL_TO_PASS"]]


# --------------------------------------------------------------------------- #
# Patches
# --------------------------------------------------------------------------- #
def patch_files(patch: str) -> list[str]:
    """Caminhos citados nos cabeçalhos 'diff --git' de um patch (lados a e b), na ordem de aparição."""
    found: list[str] = []
    for m in re.finditer(r"^diff --git a/(.+?) b/(.+)$", patch or "", re.M):
        for p in m.groups():
            p = p.strip()
            if ".." not in Path(p).parts and not Path(p).is_absolute() and p not in found:
                found.append(p)
    return found


def patch_python_files(patch: str) -> list[str]:
    return [p for p in patch_files(patch) if p.endswith(".py")]


def apply_patch(directory: Path, patch: str, label: str) -> None:
    """Aplica um patch na pasta (que é um repositório git descartável)."""
    p = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=directory, input=patch,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    if p.returncode != 0:
        raise SWEError(f"Não foi possível aplicar o {label}: {p.stderr.strip()[-800:]}")


def build_versions(repo: "Repo", inst: dict, workdir: Path) -> tuple:
    """Monta as árvores parciais buggy (base + test_patch) e fixed (buggy + patch).

    Só os arquivos citados nos patches são exportados; os demais são buscados sob demanda
    (PyTree). Devolve (buggy, fixed, caminhos .py do patch, caminhos .py do test_patch)."""
    src_paths = patch_python_files(inst["patch"])
    test_paths = [p for p in patch_python_files(inst["test_patch"]) if p not in src_paths]
    bdir, fdir = workdir / "buggy", workdir / "fixed"
    for d in (bdir, fdir):
        shutil.rmtree(d, ignore_errors=True)
    export_commit_files(repo, inst["base_commit"], sorted(set(patch_files(inst["patch"]) + patch_files(inst["test_patch"]))), bdir)
    run(["git", "init", "-q"], cwd=bdir)
    apply_patch(bdir, inst["test_patch"], "test_patch")
    shutil.copytree(bdir, fdir, ignore=shutil.ignore_patterns(".git"))
    run(["git", "init", "-q"], cwd=fdir)
    apply_patch(fdir, inst["patch"], "patch")
    return bdir, fdir, src_paths, test_paths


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
        raise SWEError(f"git diff falhou ({p.returncode}): {p.stderr.strip()}")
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
# AST: função/método que contém cada linha (módulo ast da biblioteca padrão)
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
    visibility: str = ""  # public, protected, private ou n/a (funções aninhadas)

    @property
    def key(self) -> tuple:
        return (self.cls, self.name, self.signature, self.ordinal)


def module_name(rel: str) -> str:
    """'pkg/mod.py' -> 'pkg.mod'; 'pkg/__init__.py' -> 'pkg'."""
    parts = Path(rel).with_suffix("").parts
    if parts and parts[-1] == "__init__" and len(parts) > 1:
        parts = parts[:-1]
    return ".".join(parts)


class PythonIndexer:
    """Indexa funções e métodos de um arquivo Python.

    `cls` é o caminho qualificado do escopo: módulo (funções de módulo), módulo.Classe (métodos)
    ou módulo.Classe.metodo.<locals> (funções aninhadas). O intervalo inclui os decoradores."""

    def __init__(self):
        self.warned: set = set()

    @staticmethod
    def _signature(node) -> str:
        a = node.args
        names = [x.arg for x in getattr(a, "posonlyargs", [])] + [x.arg for x in a.args]
        if a.vararg:
            names.append("*" + a.vararg.arg)
        elif a.kwonlyargs:
            names.append("*")
        names += [x.arg for x in a.kwonlyargs]
        if a.kwarg:
            names.append("**" + a.kwarg.arg)
        return f"{node.name}({', '.join(names)})"

    @staticmethod
    def _visibility(name: str, nested: bool) -> str:
        if nested:
            return "n/a"
        if name.startswith("__") and name.endswith("__"):
            return "public"
        if name.startswith("__"):
            return "private"
        return "protected" if name.startswith("_") else "public"

    def index(self, path: Path, rel: Optional[str] = None) -> list[MethodInfo]:
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError) as e:
            if str(path) not in self.warned:
                self.warned.add(str(path))
                log(f"  aviso: não foi possível analisar {rel or path} ({e}); sem métodos nesse arquivo.")
            return []
        module = module_name(rel) if rel else path.stem
        methods: list[MethodInfo] = []
        seen: dict[tuple, int] = {}

        def visit(node, scope: str, in_class: bool, in_func: bool) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.ClassDef):
                    visit(child, f"{scope}.{child.name}", True, in_func)
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    sig = self._signature(child)
                    if in_func:
                        kind = "function"
                    elif in_class:
                        kind = "constructor" if child.name == "__init__" else "method"
                    else:
                        kind = "function"
                    start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                    k = (scope, child.name, sig)
                    seen[k] = seen.get(k, -1) + 1
                    methods.append(MethodInfo(scope, child.name, kind, sig, start, child.end_lineno or child.lineno,
                                              seen[k], self._visibility(child.name, in_func)))
                    visit(child, f"{scope}.{child.name}.<locals>", False, True)
                else:
                    visit(child, scope, in_class, in_func)

        visit(tree, module, False, False)
        return methods


def make_indexer() -> PythonIndexer:
    return PythonIndexer()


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
    old_methods = indexer.index(b, path) if b else []
    new_methods = indexer.index(f, path) if f else []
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


def export_commit_files(repo: "Repo", rev: str, paths: list[str], dest: Path, clean: bool = True) -> None:
    """Grava em `dest` o conteúdo dos arquivos no commit `rev` (ignora os que não existem nele)."""
    if clean:
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    for path in paths:
        p = subprocess.run(["git", "--git-dir", str(repo.path), "show", f"{rev}:{path}"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode == 0:
            (dest / path).parent.mkdir(parents=True, exist_ok=True)
            (dest / path).write_bytes(p.stdout)


# --------------------------------------------------------------------------- #
# Método focal: contém uma linha da pilha de falha E foi alterado pela correção
# --------------------------------------------------------------------------- #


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
                 tree: "PyTree") -> Optional[dict]:
    """Identifica os métodos focais. Um método é focal se cumprir os dois requisitos:

      1. contém uma linha da pilha de falha de algum teste de gatilho (frames de código-fonte
         do projeto; frames de testes, do runner, da biblioteca padrão e de site-packages não contam);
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
            loc = tree.find(fr["file"])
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
# Pilha de falha: leitura dos tracebacks do log (pytest, unittest do Django, bin/test do SymPy)
# --------------------------------------------------------------------------- #
PYTEST_HEADER = re.compile(r"^_{2,}\s+(.+?)\s+_{2,}$")
EQ_LINE = re.compile(r"^={20,}$")
PYTEST_EQ = re.compile(r"^={3,}")
UNITTEST_HEADER = re.compile(r"^(?:FAIL|ERROR): (.+?)\s*$")
CHAIN_RE = re.compile(r"^(The above exception was the direct cause of the following exception:|"
                      r"During handling of the above exception, another exception occurred:)\s*$")
NATIVE_FRAME = re.compile(r'^\s*File "(.+?)", line (\d+), in (.+?)\s*$')
PYTEST_FRAME = re.compile(r"^(\S+?\.py):(\d+): ?(.*)$")
CAPTURED = re.compile(r"^(-{3,} Captured|-{3,} Logging|Captured (?:stdout|stderr|log))")
EXC_LINE = re.compile(r"^([A-Za-z_][\w.]*)(?::\s?(.*))?$")

FOCAL_CRITERION = "linha_que_falha_e_metodo_alterado"


def repo_relative(path: str) -> str:
    """Caminho do frame relativo à raiz do repositório; caminhos de fora (site-packages, stdlib)
    ficam absolutos ou com '..' e não são tratados como código do projeto."""
    p = path.replace("\\", "/")
    if p.startswith("/testbed/"):
        return p[len("/testbed/"):]
    return p[2:] if p.startswith("./") else p


def split_sections(output: str) -> list[dict]:
    """Divide a saída dos testes nas seções de falha: {header, kind, lines}."""
    lines = output.splitlines()
    sections: list[dict] = []
    cur = None
    for i, line in enumerate(lines):
        m = PYTEST_HEADER.match(line)
        if m:
            cur = {"header": m.group(1), "kind": "pytest", "lines": []}
            sections.append(cur)
            continue
        m = UNITTEST_HEADER.match(line)
        if m and i > 0 and EQ_LINE.match(lines[i - 1]):
            cur = {"header": m.group(1), "kind": "unittest", "lines": []}
            sections.append(cur)
            continue
        if cur is None:
            continue
        if (cur["kind"] == "pytest" and PYTEST_EQ.match(line)) or \
                (cur["kind"] == "unittest" and (EQ_LINE.match(line) or line.startswith("Ran "))):
            cur = None
            continue
        if re.fullmatch(r"-{20,}", line):
            continue
        cur["lines"].append(line)
    return sections


def _parse_block(lines: list[str]) -> dict:
    """Um traceback sem encadeamento. Frames em ordem de leitura (do mais externo ao mais interno)."""
    frames: list[dict] = []
    exception = message = None
    native = [i for i, l in enumerate(lines) if l.startswith("Traceback (most recent call last):")]
    if native:
        body = lines[native[-1] + 1:]
        for l in body:
            fm = NATIVE_FRAME.match(l)
            if fm:
                frames.append({"method": fm.group(3), "file": repo_relative(fm.group(1)),
                               "line": int(fm.group(2)), "raw": l.strip()})
            elif exception is None and l.strip() and not l.startswith((" ", "\t")):
                head, _, msg = l.strip().partition(": ")
                exception, message = head, (msg or None)
    else:
        marker = None
        for l in lines:
            fm = PYTEST_FRAME.match(l)
            if fm:
                rest = fm.group(3).strip()
                method = rest[3:].strip() if rest.startswith("in ") else None
                if rest and method is None:
                    marker = rest  # o último frame mostra o tipo da exceção
                frames.append({"method": method, "file": repo_relative(fm.group(1)),
                               "line": int(fm.group(2)), "raw": l.strip()})
            elif exception is None and re.match(r"^E {3}\S", l):
                text = l[4:].strip()
                em = EXC_LINE.match(text)
                if em and (em.group(2) is not None or em.group(1)[:1].isupper()):
                    exception, message = em.group(1), (em.group(2) or None)
                else:  # 'assert a == b' sem tipo de exceção
                    exception, message = "AssertionError", text
        if exception is None and marker:
            exception = marker.split(":")[0].strip() or None
    return {"exception": exception, "message": message, "frames": frames}


def parse_body(lines: list[str]) -> dict:
    """Interpreta o corpo de uma falha. Devolve {exception, message, caused_by, frames} com os
    frames do mais interno ao mais externo. Em exceções encadeadas vale a última; as anteriores
    entram em caused_by."""
    cut = next((i for i, l in enumerate(lines) if CAPTURED.match(l)), len(lines))
    lines = lines[:cut]
    blocks, cur = [], []
    for l in lines:
        if CHAIN_RE.match(l):
            blocks.append(cur)
            cur = []
        else:
            cur.append(l)
    blocks.append(cur)
    parsed = [_parse_block(b) for b in blocks]
    main = parsed[-1]
    if not main["frames"] and len(parsed) > 1:
        main = next((p for p in reversed(parsed) if p["frames"]), main)
    caused = [f"{p['exception']}: {p['message']}" if p["message"] else str(p["exception"])
              for p in parsed if p is not main and p["exception"]]
    return {"exception": main["exception"], "message": main["message"], "caused_by": caused,
            "frames": list(reversed(main["frames"]))}


def split_test_id(test: str) -> tuple:
    """(arquivo ou None, nome do teste sem parâmetros) de um id do SWE-bench.

    pytest 'path.py::Classe::teste[param]'; Django 'teste (modulo.Classe)'; SymPy 'teste'."""
    if "::" in test:
        parts = test.split("::")
        return parts[0], re.split(r"\[", parts[-1])[0]
    m = re.match(r"^(\w+) \(", test)
    return None, (m.group(1) if m else test.split("[")[0].strip())


def match_section(test: str, sections: list[dict], single: bool) -> Optional[dict]:
    """Seção de falha do teste (por nome); com um único teste e uma única seção, a própria seção."""
    candidates = []
    if "::" in test:
        parts = test.split("::")
        last = parts[-1]
        cls = parts[-2] if len(parts) > 2 else None
        for s in sections:
            h = re.sub(r"^ERROR at (?:setup|teardown) of ", "", s["header"])
            if h in (last, f"{cls}.{last}" if cls else last) or h.endswith("." + last):
                candidates.append(s)
            elif h.startswith("ERROR collecting ") and h.split("ERROR collecting ", 1)[1].strip() == parts[0]:
                candidates.append(s)
    else:
        for s in sections:
            h = s["header"]
            if h == test or h.startswith(test + " ") or test.startswith(h + " ") or h.endswith(":" + test):
                candidates.append(s)
    if len(candidates) > 1:  # o mesmo teste pode ter seções de setup/teardown e de chamada
        exact = [s for s in candidates if not s["header"].startswith(("ERROR at ", "ERROR collecting"))]
        candidates = exact or candidates
    if candidates:
        return candidates[0]
    return sections[0] if single and len(sections) == 1 else None


def parse_failure(test: str, section: dict) -> dict:
    """Converte uma seção de falha em {test, exception, message, caused_by, frames}."""
    body = parse_body(section["lines"])
    return {"test": test, **body}


class PyTree:
    """Localiza arquivos Python do projeto na versão buggy.

    `root` é a árvore parcial; arquivos que não estão nela são buscados sob demanda no commit base."""
    TEST_PATH = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_tests?\.py$|(^|/)conftest\.py$")

    def __init__(self, root: Path, source_files=(), test_files=(), repo: Optional["Repo"] = None,
                 rev: Optional[str] = None):
        self.root = root
        self.sources = set(source_files)   # arquivos do patch: são código-fonte
        self.tests = set(test_files)       # arquivos do test_patch
        self.repo, self.rev = repo, rev
        self.missing: set = set()

    def role(self, rel: str) -> str:
        if rel in self.sources:
            return "source"
        return "test" if rel in self.tests or self.TEST_PATH.search(rel) else "source"

    def find(self, rel: Optional[str]) -> Optional[tuple]:
        """(papel, caminho absoluto, caminho relativo) ou None se o arquivo não é do projeto."""
        if not rel or rel.startswith(("/", "..")) or not rel.endswith(".py") or rel in self.missing:
            return None
        p = self.root / rel
        if not p.is_file():
            if self.repo is None or self.rev is None:
                return None
            export_commit_files(self.repo, self.rev, [rel], self.root, clean=False)
            if not p.is_file():
                self.missing.add(rel)
                return None
        return self.role(rel), p, rel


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


def build_trace(failures: dict[str, Optional[dict]], tree: PyTree,
                src_files: list[dict], get_indexer: Callable) -> list[dict]:
    """Para cada teste de gatilho, monta o caminho do teste até o código corrigido.

    `failures` mapeia o teste à falha (de parse_failure) ou None se ele não falhou.
    `chain` vem em ordem de execução (do teste até o ponto da exceção) e só inclui frames de
    arquivos do projeto (código-fonte e testes); cada frame de código-fonte indica se a
    correção alterou a função e quais linhas foram removidas/adicionadas.
    """
    indexer = get_indexer()
    cache: dict[Path, list[MethodInfo]] = {}

    def methods_of(p: Path, rel: str) -> list[MethodInfo]:
        if p not in cache:
            cache[p] = indexer.index(p, rel)
        return cache[p]

    def hunks_for(rel: str) -> list[dict]:
        return next((f["hunks"] for f in src_files if f["path"] == rel), [])

    out = []
    for test, fail in failures.items():
        test_file, test_name = split_test_id(test)
        entry: dict = {
            "test": test,
            "failed_on_buggy": fail is not None,
            "exception": fail["exception"] if fail else None,
            "message": fail["message"] if fail else None,
            "caused_by": fail["caused_by"] if fail else [],
            "test_code": None, "failing_test_line": None, "chain": [],
            "fix_frames": [],
        }
        frames = fail["frames"] if fail else []
        loc = tree.find(test_file) if test_file else None
        if not loc:
            # Django/SymPy: o id não traz o arquivo. Usa o frame de teste mais externo com o nome do teste.
            own = [fr for fr in frames if (tree.find(fr["file"]) or ("",))[0] == "test"]
            named = [fr for fr in own if fr["method"] == test_name]
            pick = (named or own[-1:] or [None])[-1]
            loc = tree.find(pick["file"]) if pick else None
        if loc:
            for m in methods_of(loc[1], loc[2]):
                if m.name == test_name and m.kind in ("method", "function"):
                    entry["test_code"] = {"file": loc[2], "start_line": m.start, "end_line": m.end,
                                          "source": _snippet(loc[1], m.start, m.end)}
                    break
        chain = []
        for idx, fr in enumerate(frames):
            found = tree.find(fr["file"])
            if not found:
                continue  # frame do runner, da biblioteca padrão ou de site-packages
            role, path, rel = found
            ln = fr["line"]
            inside = [m for m in methods_of(path, rel) if m.start <= ln <= m.end]
            m = min(inside, key=lambda x: x.end - x.start) if inside else None
            item = {
                "stack_index": idx, "role": role, "file": rel, "line": ln,
                "class": m.cls if m else module_name(rel),
                "method": m.name if m else (fr["method"] or "<module>"),
                "signature": m.signature if m else (fr["method"] or "<module>"),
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
                    else:  # inserção pura depois de old_start
                        touched = m.start <= h["old_start"] < m.end
                    if touched:
                        hs.append({"old_start": h["old_start"], "new_start": h["new_start"],
                                   "removed": h["removed"], "added": h["added"]})
                item["touched_by_fix"] = bool(hs)
                item["fix_hunks"] = hs
                item["failing_line_removed_by_fix"] = any(r["line"] == ln for h in hs for r in h["removed"])
            chain.append(item)
        # frame do próprio teste (o ponto do teste que "quebra")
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
                  "```python", tc["source"], "```", ""]
        fl = t.get("failing_test_line")
        if fl:
            L += ["### Linha do teste que quebra", "",
                  f"`{fl['file']}:{fl['line']}`", "", "```python", fl["text"], "```", ""]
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
                    L += ["```python", c["snippet"], "```", ""]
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
def _method_to_dict(method: MethodInfo, rel: str, line: int) -> dict:
    return {"file": rel, "class": method.cls, "method": method.name, "signature": method.signature,
            "kind": method.kind, "visibility": method.visibility, "start_line": method.start,
            "end_line": method.end, "evidence": {"type": "source_line", "line": line}}


def _innermost(methods: list[MethodInfo], line: int) -> Optional[MethodInfo]:
    inside = [m for m in methods if m.start <= line <= m.end]
    return min(inside, key=lambda m: m.end - m.start) if inside else None


def analyze_real_project(project_path: str, source_file: Optional[str] = None,
                         line_number: Optional[int] = None,
                         stack_trace_path: Optional[str] = None) -> dict:
    """Analisa traceback ou arquivo/linha em código Python atual; não requer o SWE-bench."""
    root = Path(project_path).expanduser().resolve()
    if not root.is_dir():
        raise SWEError(f"Pasta do projeto não encontrada: {root}")
    if bool(source_file) != (line_number is not None):
        raise SWEError("Use --source-file e --line juntos.")
    if not stack_trace_path and not source_file:
        raise SWEError("No modo projeto real, informe --source-file/--line ou --stack-trace.")
    if stack_trace_path and source_file:
        raise SWEError("Escolha uma evidência: --stack-trace ou --source-file/--line, não ambas.")
    indexer = make_indexer()
    focal, candidates, evidence = None, [], None
    if source_file:
        given = Path(source_file).expanduser()
        file_path = (root / given).resolve() if not given.is_absolute() else given.resolve()
        try:
            rel = file_path.relative_to(root).as_posix()
        except ValueError:
            raise SWEError("--source-file deve apontar para um arquivo dentro de --project-path.")
        if not file_path.is_file():
            raise SWEError(f"Arquivo Python não encontrado: {file_path}")
        if int(line_number) < 1:
            raise SWEError("O número da linha deve ser maior ou igual a 1.")
        m = _innermost(indexer.index(file_path, rel), int(line_number))
        evidence = {"type": "source_line", "file": rel, "line": int(line_number)}
        if m:
            focal = _method_to_dict(m, rel, int(line_number))
            candidates = [focal]
    else:
        trace_path = Path(stack_trace_path).expanduser().resolve()
        if not trace_path.is_file():
            raise SWEError(f"Arquivo de traceback não encontrado: {trace_path}")
        fail = parse_body(trace_path.read_text(encoding="utf-8", errors="replace").splitlines())
        evidence = {"type": "stack_trace", "file": str(trace_path), "frames_found": len(fail["frames"])}
        for idx, fr in enumerate(fail["frames"]):  # do mais interno ao mais externo
            rel = fr["file"]
            p = root / rel if not rel.startswith("/") else Path(rel)
            if not p.is_file() or root not in p.resolve().parents:
                # caminho do traceback pode ser de outra máquina: tenta pelo sufixo dentro do projeto
                tail = Path(rel).name
                hits = [q for q in root.rglob(tail) if q.is_file() and q.as_posix().endswith(rel.lstrip("/")[-60:])] \
                    if tail.endswith(".py") else []
                if not hits:
                    continue
                p = hits[0]
            prel = p.resolve().relative_to(root).as_posix()
            m = _innermost(indexer.index(p, prel), fr["line"])
            if m:
                item = _method_to_dict(m, prel, fr["line"])
                item["evidence"].update({"type": "stack_trace", "frame": fr["raw"], "frame_index": idx})
                candidates.append(item)
                focal = focal or item
                break
    if focal and evidence["type"] == "stack_trace":
        reason = "primeiro frame do traceback (do mais interno) mapeado para uma função do projeto"
    elif focal:
        reason = "função que contém a linha informada"
    else:
        reason = "nenhuma evidência fornecida pôde ser associada a uma função Python do projeto"
    return {
        "schema_version": SCHEMA_VERSION, "analysis_mode": "real_project_ast", "project_path": str(root),
        "evidence": evidence, "status": "candidate_found" if focal else "not_found",
        "focal_method_candidate": focal, "candidates": candidates, "selection_reason": reason,
        "limitations": [
            "O método retornado é um candidato baseado na evidência, não uma confirmação causal do defeito.",
            "Sem traceback, linha de falha, teste ou outra evidência, a AST sozinha não determina o método focal."],
        "provenance": {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(), "ast": "python-ast"},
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
        req = urllib.request.Request(api, headers={"User-Agent": "swebench-bug-info", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            created, resolved = pick(json.load(r))
        return {"created": iso(parse_dt(created)), "resolved": iso(parse_dt(resolved))}
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        return {"note": f"falha ao consultar o relatório: {e}"}



# --------------------------------------------------------------------------- #
# Montagem do resultado
# --------------------------------------------------------------------------- #
def collect(args, inst: Optional[dict] = None) -> dict:
    get_indexer = functools.lru_cache(maxsize=1)(make_indexer)
    if inst is None:
        found = load_instances(args.dataset, args.split, [args.target])
        inst = next((i for i in found if i["instance_id"] == args.target), None)
        if inst is None:
            raise SWEError(f"Instância '{args.target}' não encontrada em {args.dataset} ({args.split}).")
    instance_id, repo_name = inst["instance_id"], inst["repo"]
    base_rev = inst["base_commit"]
    report_id, report_url, report_title = issue_report(inst)

    sw = SWEBench(Path(args.workdir).expanduser().resolve())
    workdir = sw.workdir / instance_id
    pr = None
    if not args.no_github and pr_number(inst):
        pr = github_get(f"/repos/{repo_name}/pulls/{pr_number(inst)}")
    fixed_rev = (pr or {}).get("merge_commit_sha")

    git_dir = sw.ensure_repo(repo_name, [base_rev, fixed_rev])
    repo = Repo(str(git_dir))
    bdir, fdir, source_paths, test_paths = build_versions(repo, inst, workdir)

    versions = {
        "buggy": repo.commit(base_rev) or {"commit": base_rev, "commit_date": None, "message_subject": None},
        "fixed": (repo.commit(fixed_rev) if fixed_rev else None) or
                 {"commit": fixed_rev, "commit_date": iso(parse_dt((pr or {}).get("merged_at"))),
                  "message_subject": None},
    }

    src_files, src_methods, src_non = collect_changes(source_paths, bdir, fdir, get_indexer, args.with_source)
    old_tests = workdir / "testdiff" / "old"
    export_commit_files(repo, base_rev, test_paths, old_tests)
    test_files, test_methods, test_non = collect_changes(test_paths, old_tests, bdir, get_indexer, args.with_source)
    other_files = [p for p in patch_files(inst["patch"]) if not p.endswith(".py")]

    tree = PyTree(bdir, source_paths, test_paths, repo, base_rev)
    modified_classes = sorted({m["class"] for m in src_methods if m["buggy"]})

    trigger_tests = trigger_tests_of(inst)
    trigger = [t["test"] for t in trigger_tests]
    if not trigger:
        log("  aviso: a instância não tem testes FAIL_TO_PASS.")

    want_trace = getattr(args, "trace", False)
    failures: dict[str, Optional[dict]] = {}
    verification = None
    need_run = bool(trigger) and not args.no_run and bool(src_methods or want_trace or args.verify)
    if need_run:
        on_buggy = sw.run_tests(inst, "buggy", workdir, args.timeout, args.rerun)
        failed_buggy = [t for t in trigger if status_of(on_buggy["status"], t) == "failed"]
        sections = split_sections(on_buggy["output"])
        for t in trigger_tests:
            st = status_of(on_buggy["status"], t["test"])
            section = match_section(t["test"], sections, single=(len(trigger) == 1 and len(failed_buggy) == 1)) \
                if st == "failed" else None
            if section:
                fail = parse_failure(t["test"], section)
                t["stack_top"] = [f["raw"] for f in fail["frames"][:5]]
                if not fail["frames"]:
                    fail = None
                    log(f"  aviso: sem frames na falha de {t['test']}.")
            else:
                fail = None
                log(f"  aviso: {t['test']} não falhou na execução local da versão buggy ({st}) "
                    "ou sua falha não foi encontrada no log; sem pilha de chamadas.")
            failures[t["test"]] = fail
        if args.verify:
            log("  verificando reprodução na versão corrigida...")
            on_fixed = sw.run_tests(inst, "fixed", workdir, args.timeout, args.rerun)
            sb = {t: status_of(on_buggy["status"], t) for t in trigger}
            sf = {t: status_of(on_fixed["status"], t) for t in trigger}
            verification = {
                "failing_on_buggy": [t for t in trigger if sb[t] == "failed"],
                "failing_on_fixed": [t for t in trigger if sf[t] == "failed"],
                "status_on_buggy": sb, "status_on_fixed": sf,
                # um teste ausente ou ignorado na versão corrigida não conta como aprovado
                "reproduced": all(sb[t] == "failed" and sf[t] == "passed" for t in trigger),
            }
    trace = build_trace(failures, tree, src_files, get_indexer) if (want_trace and failures) else None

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

    bd, fd = parse_dt(versions["buggy"].get("commit_date")), parse_dt(versions["fixed"].get("commit_date"))
    pr_created = parse_dt(inst.get("created_at")) or parse_dt((pr or {}).get("created_at"))
    parents = versions["fixed"].get("parents") or []
    temporal = {
        "buggy_commit_date": versions["buggy"].get("commit_date"),
        "fixed_commit_date": versions["fixed"].get("commit_date"),
        "buggy_author_date": versions["buggy"].get("author_date"),
        "fixed_author_date": versions["fixed"].get("author_date"),
        "buggy_to_fixed_hours": delta_hours(bd, fd),
        "buggy_is_parent_of_fixed": (base_rev in parents) if parents else None,
        "pull_request": {"created": iso(pr_created), "merged": (pr or {}).get("merged_at"),
                         "created_to_merged_days": delta_days(pr_created, parse_dt((pr or {}).get("merged_at")))},
        "report": None,
        "files_history": [],
    }
    report = {"id": report_id, "url": report_url, "title": report_title, "created": None, "resolved": None}
    if args.fetch_report_dates:
        dates = fetch_report_dates(report_url) if report_url else {"note": "instância sem relatório"}
        report.update({k: v for k, v in dates.items() if k in ("created", "resolved")})
        cr, rs = parse_dt(report["created"]), parse_dt(report["resolved"])
        temporal["report"] = {"created": report["created"], "resolved": report["resolved"],
                              "report_to_resolution_days": delta_days(cr, rs),
                              "report_to_fixed_commit_days": delta_days(cr, fd),
                              **({"note": dates["note"]} if "note" in dates else {})}
    for fe in src_files:
        h = repo.file_history(base_rev, fe["path"]) if fe["status"] != "added" else None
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
                h = repo.range_history(base_rev, m["file"], m["buggy"]["start_line"], m["buggy"]["end_line"])
                if h:
                    h.update({"file": m["file"], "signature": m.get("previous_signature") or m["signature"],
                              "approximate": True})
                    temporal["methods_history"].append(h)

    try:
        from importlib.metadata import version as pkg_version
        sw_version = pkg_version("swebench")
    except Exception:
        sw_version = None
    return {
        "schema_version": SCHEMA_VERSION,
        "bug_id": instance_id, "project": repo_name, "commit_hash": fixed_rev,
        "repository": {"program": repo_name.split("/")[-1], "url": f"https://github.com/{repo_name}", "vcs": "git"},
        "instance": {"dataset": args.dataset, "split": args.split, "version": inst.get("version"),
                     "environment_setup_commit": inst.get("environment_setup_commit"),
                     "created_at": inst.get("created_at"), "difficulty": inst.get("difficulty"),
                     "pass_to_pass_count": len(inst["PASS_TO_PASS"])},
        "report": report,
        "versions": versions,
        "reproduction": {
            "commands": {
                "checkout_buggy": f"git clone https://github.com/{repo_name} && git checkout {base_rev} && git apply test_patch.diff",
                "checkout_fixed": "checkout_buggy && git apply patch.diff",
                "run_tests": "swebench.harness.run_evaluation.run_instance (buggy: skip_patch=True; fixed: patch do dataset)",
            },
            "strategy": "SWE-bench (base_commit + test_patch; correção = patch)",
            "build_tool": "pip (imagem Docker do SWE-bench)",
            "trigger_tests": trigger_tests,
            "modified_classes": modified_classes,
            "verification": verification,
        },
        "changes": {
            "source_files": src_files, "test_files": test_files, "other_files": other_files,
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
            "schema_version": SCHEMA_VERSION, "swebench_version": sw_version,
            "dataset": args.dataset, "split": args.split, "workdir": str(workdir),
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
# Sorteio de projetos (repositórios) e bugs (--draw)
# --------------------------------------------------------------------------- #
N_PROJECTS = 5
N_BUGS = 20


def list_bugs(instances: list[dict]) -> dict[str, list[str]]:
    """Devolve {repositório: [ids das instâncias]}."""
    projects: dict[str, list[str]] = {}
    for inst in instances:
        projects.setdefault(inst["repo"], []).append(inst["instance_id"])
    return {p: sorted(ids) for p, ids in sorted(projects.items())}


def draw_bugs(projects: dict[str, list[str]], seed: int, n_projects: int = N_PROJECTS,
              n_bugs: int = N_BUGS, min_bugs: int = 1) -> dict[str, list[str]]:
    """Sorteia repositórios (com pelo menos `min_bugs` instâncias) e até `n_bugs` instâncias de cada."""
    eligible = sorted(p for p, ids in projects.items() if len(ids) >= min_bugs)
    if len(eligible) < n_projects:
        raise SWEError(f"Só {len(eligible)} projeto(s) têm {min_bugs} ou mais bugs; "
                       f"são necessários {n_projects}.")
    rng = random.Random(seed)
    chosen = rng.sample(eligible, n_projects)
    return {p: sorted(rng.sample(sorted(projects[p]), min(n_bugs, len(projects[p])))) for p in chosen}


def run_draw(args) -> int:
    """Sorteia os bugs, coleta cada um e grava um único CSV: um só cabeçalho e uma linha por bug."""
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(2**32)
    instances = load_instances(args.dataset, args.split)
    by_id = {i["instance_id"]: i for i in instances}
    sample = draw_bugs(list_bugs(instances), seed, args.n_projects, args.n_bugs, args.min_bugs)
    log(f"semente: {seed}")
    for project, ids in sample.items():
        log(f"  {project} ({len(ids)}): {', '.join(i.rsplit('-', 1)[1] for i in ids)}")
    make_indexer()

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
                row = summary_row(collect(argparse.Namespace(**{**vars(args), "target": bug_id}), by_id[bug_id]))
            except Exception as e:  # um bug problemático não pode derrubar o lote
                log(f"  erro: {e}")
                failures.append(bug_id)
                continue
            if writer is None:
                writer = csv.DictWriter(handle, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
            handle.flush()
            written += 1
    log(f"gravado: {dest}")
    log(f"concluído: {written} bug(s) no CSV, {len(failures)} falha(s).")
    if failures:
        log(f"  falharam: {', '.join(failures)}")
    return 1 if failures else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Coleta informações de uma instância do SWE-bench.")
    ap.add_argument("target", nargs="?", help="id da instância (ex.: astropy__astropy-12907)")
    ap.add_argument("--dataset", default=DEFAULT_DATASET,
                    help=f"dataset (nome no Hugging Face ou arquivo .json/.jsonl/.parquet; padrão: {DEFAULT_DATASET})")
    ap.add_argument("--split", default="test", help="split do dataset (padrão: test)")
    ap.add_argument("--workdir", default="~/swebench_work",
                    help="onde ficam os clones, árvores e logs (padrão: ~/swebench_work)")
    ap.add_argument("--no-run", action="store_true", help="não executa testes (sem pilha e sem método focal)")
    ap.add_argument("--rerun", action="store_true", help="executa de novo, ignorando logs já coletados")
    ap.add_argument("--timeout", type=int, default=0,
                    help="limite por execução, em minutos (0 = padrão do harness, 30 min)")
    ap.add_argument("--no-github", action="store_true",
                    help="não consulta a API do GitHub (sem commit/data de integração do PR)")
    ap.add_argument("--output", default=".", help="pasta de saída do JSON (padrão: .)")
    ap.add_argument("--verify", action="store_true", help="executa buggy e fixed e confere os testes de gatilho")
    ap.add_argument("--with-source", action="store_true", help="inclui o código-fonte de cada método afetado")
    ap.add_argument("--fetch-report-dates", action="store_true", help="consulta datas do relatório (JIRA/GitHub)")
    ap.add_argument("--method-history", action="store_true", help="histórico git por método (aproximado)")
    ap.add_argument("--stdout", action="store_true", help="imprime o JSON no stdout em vez de gravar arquivo")
    ap.add_argument("--csv", action="store_true", help="gera um CSV resumido (uma linha por bug) junto com o JSON")
    ap.add_argument("--trace", action="store_true",
                    help="gera o rastro: código do teste, linha que falha, pilha com código e correção (<bug>_trace.md)")
    ap.add_argument("--project-path", help="modo projeto real: raiz do projeto, sem exigir o SWE-bench")
    ap.add_argument("--source-file", help="arquivo Python relativo à raiz (usar com --line)")
    ap.add_argument("--line", type=int, help="número da linha que aparece na evidência de falha")
    ap.add_argument("--stack-trace", help="arquivo de texto com traceback Python")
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
        if args.target or args.project_path or args.source_file or args.line is not None \
                or args.stack_trace or args.stdout or args.trace:
            ap.error("--draw não aceita alvo, --stdout, --trace nem as opções do modo projeto real.")
    elif args.seed is not None:
        ap.error("--seed só pode ser usado com --draw.")
    try:
        if args.draw:
            return run_draw(args)
        if args.project_path:
            if args.target:
                raise SWEError("No modo --project-path, não informe uma instância do SWE-bench.")
            data = analyze_real_project(args.project_path, args.source_file, args.line, args.stack_trace)
        else:
            if not args.target:
                raise SWEError("Informe uma instância do SWE-bench (ex.: astropy__astropy-12907) ou use --project-path para um projeto real.")
            if args.source_file or args.line is not None or args.stack_trace:
                raise SWEError("--source-file, --line e --stack-trace só podem ser usados com --project-path.")
            data = collect(args)
    except (SWEError, OSError) as e:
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
