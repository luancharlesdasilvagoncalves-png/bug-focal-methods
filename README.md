# bug-focal-methods

Ferramentas em linha de comando que, a partir de um bug de um benchmark (Java ou Python), identificam o **método focal**: o método que a correção alterou e que aparece na pilha de falha dos testes que reproduzem o bug. Também coletam os dados do bug (commits, arquivos e métodos alterados, datas, histórico) e os exportam em JSON, CSV e Markdown.

| Script | Benchmark | Identificador do bug |
|---|---|---|
| `d4j_bug_info.py` | [Defects4J](https://github.com/rjust/defects4j) | `Math-1`, ou `Math 1` |
| `gitbug_info.py` | [GitBug-Java](https://github.com/gitbugactions/gitbug-java) | `jhy-jsoup-29be991198d3`, ou `jhy-jsoup 29be99` |
| `swebench_info.py` | [SWE-bench](https://github.com/SWE-bench/SWE-bench) (Python) | `astropy__astropy-12907` |

Os três têm as mesmas funções e quase as mesmas opções.

## O que fazem

- **Método focal.** Um método é focal se (1) contém uma linha da pilha de falha de um teste de gatilho, executado na versão buggy, e (2) foi alterado pela correção. Frames de testes, do runner (JUnit, pytest...), de build e da biblioteca padrão não contam. Métodos criados pela correção ficam de fora.
- **Dados completos do bug em JSON:** commits buggy e fixed, relatório (issue ou PR), testes de gatilho, arquivos e métodos afetados com assinatura e visibilidade, mudanças fora de métodos e informações temporais.
- **Rastro do bug (`--trace`):** para cada teste de gatilho, a linha que falha, a pilha de chamadas com trechos de código e a ligação com a correção, em `<bug>_trace.md`.
- **Verificação (`--verify`):** executa buggy e fixed e confere se os testes de gatilho falham antes e passam depois.
- **Sorteio (`--draw`):** sorteia projetos e bugs, de forma repetível com `--seed`, e grava **um único CSV**.
- **Modo projeto real:** analisa um projeto qualquer a partir de uma linha de falha ou de um stack trace, sem o benchmark.
- **Histórico (`--method-history`)** e **datas do relatório (`--fetch-report-dates`)**.

## Requisitos

Comuns: Python 3.10 ou superior e `git`. Os scripts Java (`d4j_bug_info.py`, `gitbug_info.py`) também exigem `pip install tree-sitter tree-sitter-java`; o `swebench_info.py` usa o módulo `ast` do Python.

**Defects4J:** Defects4J instalado e com `init.sh` executado (`--d4j-home` ou `$D4J_HOME`), além de Java 11 e Perl.

**GitBug-Java:** GitBug-Java instalado, com `gitbug-java setup` concluído (`--gitbug-home` ou `$GITBUG_HOME`), Docker em execução sem `sudo` e execução dentro do ambiente Python (Poetry) do GitBug-Java.

**SWE-bench:** `pip install swebench datasets` (swebench 5 ou superior), Docker em execução e máquina x86_64 (as imagens são grandes). Acesso ao GitHub para o clone parcial do repositório e, opcionalmente, para a API (`GITHUB_TOKEN` evita o limite de requisições). Só instâncias em Python (SWE-bench, `_Lite`, `_Verified`).

O modo projeto real não exige nenhum dos benchmarks.

## Uso

```bash
# um bug
python3 d4j_bug_info.py Math-1 --csv --trace
python3 gitbug_info.py jhy-jsoup-29be991198d3 --csv --trace
python3 swebench_info.py astropy__astropy-12907 --csv --trace

# com verificação de reprodução e código dos métodos
python3 gitbug_info.py jhy-jsoup-29be991198d3 --verify --with-source --output ./dados

# sorteio: 3 projetos e até 5 bugs de cada, em um CSV
python3 d4j_bug_info.py --draw --csv --n-projects 3 --n-bugs 5
python3 gitbug_info.py  --draw --csv --n-projects 3 --n-bugs 5 --min-bugs 5 --seed 7
python3 swebench_info.py --draw --csv --n-projects 3 --n-bugs 5 --dataset SWE-bench/SWE-bench_Lite

# projeto real
python3 d4j_bug_info.py --project-path ./meu-projeto --source-file src/main/java/p/A.java --line 42
python3 d4j_bug_info.py --project-path ./meu-projeto --stack-trace erro.log
```

### Opções principais

| Opção | Efeito |
|---|---|
| `--output DIR` | Pasta de saída (padrão: `.`) |
| `--csv` | Gera um CSV resumido com uma linha por bug |
| `--trace` | Gera o rastro (JSON e `<bug>_trace.md`) |
| `--verify` | Executa buggy e fixed e confere os testes de gatilho |
| `--with-source` | Inclui o código de cada método afetado |
| `--method-history`, `--fetch-report-dates` | Histórico git dos métodos e datas do relatório |
| `--draw` | Sorteia bugs; usa `--n-projects`, `--n-bugs` e `--seed` |
| `--stdout` | Imprime o JSON em vez de gravar |

Só no `gitbug_info.py`:

| Opção | Efeito |
|---|---|
| `--gitbug-home`, `--python` | Pasta do GitBug-Java e interpretador do seu ambiente |
| `--act-cache-dir` | Cache do act |
| `--no-run` | Não executa testes: sem pilha e **sem método focal** |
| `--rerun` | Ignora os relatórios já coletados e executa de novo |
| `--timeout MIN` | Limite por execução, em minutos |
| `--min-bugs N` | Com `--draw`: só sorteia projetos com pelo menos N bugs |

Só no `swebench_info.py` (`--no-run`, `--rerun`, `--timeout` e `--min-bugs` valem como no GitBug-Java):

| Opção | Efeito |
|---|---|
| `--dataset`, `--split` | Dataset (nome no Hugging Face ou arquivo `.json`/`.jsonl`/`.parquet`; padrão `SWE-bench/SWE-bench_Lite`) e split |
| `--workdir DIR` | Clones, árvores e logs (padrão `~/swebench_work`) |
| `--no-github` | Não consulta a API do GitHub (sem commit e data de integração do PR) |

## Saídas

- `<bug>.json`: dados completos (`schema_version` 1.0).
- `<bug>.csv`: com `--csv`; no sorteio, `draw_<semente>.csv`.
- `<bug>_trace.md`: com `--trace`.

Colunas do CSV resumido: `project`, `bug_id`, `buggy_commit`, `buggy_commit_date`, `fixed_commit`, `fixed_commit_date`, `focal_methods`, `focal_is_public`.

`focal_methods` e `focal_is_public` são listas separadas por vírgula, na mesma ordem. `focal_is_public` usa `1` para método público e `0` para os demais. As assinaturas têm vírgula seguida de espaço (`f(int, int)`); os métodos são separados por vírgula sem espaço.

## Exemplos de saída

Planilhas com o CSV gerado pelo `--draw` de cada script:

- [Defects4J (`d4j_bug_info.py`)](https://docs.google.com/spreadsheets/d/1mhWg74DBw2wGl2cb7R0KcA5SyeWWL5zI0rk5ZOuRtAQ/edit?usp=sharing)
- [GitBug-Java (`gitbug_info.py`)](https://docs.google.com/spreadsheets/d/1xoL_mFCVLI69yj_hlhvKp8dWzAixJktEG6k2TnXhnpE/edit?usp=sharing)

Exemplo do Defects4J (hashes abreviados para 7 caracteres e datas sem o horário; a planilha tem os valores completos):

| project | bug_id | buggy_commit | buggy_commit_date | fixed_commit | fixed_commit_date | focal_methods | focal_is_public |
|---|---|---|---|---|---|---|---|
| Codec | Codec-11 | 9999937 | 2012-03-02 | 7e8c20b | 2012-03-07 | `org.apache.commons.codec.net.QuotedPrintableCodec.decodeQuotedPrintable(byte[])` | 1 |
| Codec | Codec-12 | caa142d | 2012-03-18 | 1fc451c | 2012-03-19 |  |  |
| Codec | Codec-17 | 1a4d9cc | 2016-11-19 | d2f2709 | 2017-03-26 | `org.apache.commons.codec.binary.StringUtils.newStringIso8859_1(byte[])` | 1 |
| Gson | Gson-5 | af68d70 | 2016-01-18 | 8383f5c | 2016-02-02 |  |  |
| Gson | Gson-13 | 41e48f7 | 2017-04-18 | 9a24219 | 2017-04-19 |  |  |
| Gson | Gson-16 | ee691fb | 2017-07-21 | 03a72e7 | 2017-07-31 |  |  |
| Collections | Collections-3 | 3f09772 | 2006-07-18 | 66c4b99 | 2006-08-02 |  |  |
| Collections | Collections-6 | 95a3fec | 2007-08-19 | 1d56105 | 2007-08-20 |  |  |
| Collections | Collections-27 | 7a72b19 | 2015-11-14 | 3eee44c | 2015-11-14 |  |  |
| Mockito | Mockito-14 | c478a88 | 2010-03-17 | 9b2cf80 | 2010-03-17 | `org.mockito.internal.MockHandler.handle(Invocation)` | 1 |
| Mockito | Mockito-16 | 188cbae | 2009-11-21 | 620f8fa | 2009-11-22 |  |  |
| Mockito | Mockito-38 | a663d2f | 2009-06-20 | c1f2c4e | 2009-07-09 | `org.mockito.internal.verification.argumentmatching.ArgumentMatchingTool.toStringEquals(Matcher, Object)` | 0 |
| JacksonXml | JacksonXml-3 | 23ab583 | 2016-08-18 | 79a4b57 | 2016-08-18 |  |  |
| JacksonXml | JacksonXml-4 | 4c6a8b9 | 2016-11-14 | 2c5f6f4 | 2016-11-14 |  |  |
| JacksonXml | JacksonXml-6 | 17f3969 | 2018-12-05 | 8fd9463 | 2018-12-05 |  |  |

Exemplo do GitBug-Java (bug com método focal):

| project | bug_id | buggy_commit | buggy_commit_date | fixed_commit | fixed_commit_date | focal_methods | focal_is_public |
|---|---|---|---|---|---|---|---|
| traccar-traccar | traccar-traccar-046076aeb6f0 | 2ed386e | 2023-01-02 | 046076a | 2023-01-03 | `org.traccar.protocol.Gt06ProtocolDecoder.decodeBasic(Channel, SocketAddress, ByteBuf)` | 0 |

Ainda não há planilha de exemplo do SWE-bench (gere uma com `swebench_info.py --draw --csv`). Nos exemplos acima, as linhas com `focal_methods` e `focal_is_public` vazios são bugs sem método focal (veja as observações abaixo).

## Observações

- **Tempo.** No GitBug-Java, a execução dos testes (`gitbug-java run`) é a etapa mais lenta: roda o workflow inteiro do projeto no Docker. Checkouts e relatórios são reaproveitados, então repetir o comando com a mesma `--seed` retoma de onde parou.
- **Bugs sem método focal.** Acontece quando a falha ocorre em método não alterado pela correção, quando o teste não falha na execução local ou com `--no-run`. O JSON explica o motivo em `focal_evidence`.
- **SWE-bench: commits.** O dataset não traz o commit da correção. `buggy_commit` é o `base_commit` e `fixed_commit` é o `merge_commit_sha` do PR, obtido na API do GitHub. A versão buggy é o `base_commit` com o `test_patch` aplicado. No sorteio, "projeto" é o repositório (o Lite tem 12).
- **SWE-bench: execução.** Os testes rodam pelo harness oficial no Docker; as pilhas vêm dos tracebacks do log (pytest, Django e SymPy). Funções e métodos Python são indexados; visibilidade por nome: sem sublinhado = público, `_x` e `__x` = não público.
- **GitBug-Java: tamanho do sorteio.** Só dois projetos têm 20 ou mais bugs (de 55 projetos e 199 bugs); `--n-bugs` é um máximo por projeto.

## Estrutura do repositório

```
.
├── README.md
├── LICENSE
├── requirements.txt        # tree-sitter, tree-sitter-java (scripts Java); swebench, datasets (SWE-bench)
├── d4j_bug_info.py
├── gitbug_info.py
├── swebench_info.py
└── examples/               # exemplos de JSON, CSV e rastro
```
