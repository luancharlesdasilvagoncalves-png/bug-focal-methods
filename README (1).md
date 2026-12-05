# bug-focal-methods

Ferramentas em linha de comando que, a partir de um bug de um benchmark Java, identificam o **método focal**: o método que a correção alterou e que aparece na pilha de falha dos testes que reproduzem o bug. Também coletam os dados do bug (commits, arquivos e métodos alterados, datas, histórico) e os exportam em JSON, CSV e Markdown.

| Script | Benchmark | Identificador do bug |
|---|---|---|
| `d4j_bug_info.py` | [Defects4J](https://github.com/rjust/defects4j) | `Math-1`, ou `Math 1` |
| `gitbug_info.py` | [GitBug-Java](https://github.com/gitbugactions/gitbug-java) | `jhy-jsoup-29be991198d3`, ou `jhy-jsoup 29be99` |

Os dois têm as mesmas funções e quase as mesmas opções.

## O que fazem

- **Método focal.** Um método é focal se (1) contém uma linha da pilha de falha de um teste de gatilho, executado na versão buggy, e (2) foi alterado pela correção. Frames de testes, JUnit, build e JDK não contam. Métodos criados pela correção ficam de fora.
- **Dados completos do bug em JSON:** commits buggy e fixed, relatório (issue ou PR), testes de gatilho, arquivos e métodos afetados com assinatura e visibilidade, mudanças fora de métodos e informações temporais.
- **Rastro do bug (`--trace`):** para cada teste de gatilho, a linha que falha, a pilha de chamadas com trechos de código e a ligação com a correção, em `<bug>_trace.md`.
- **Verificação (`--verify`):** executa buggy e fixed e confere se os testes de gatilho falham antes e passam depois.
- **Sorteio (`--draw`):** sorteia projetos e bugs, de forma repetível com `--seed`, e grava **um único CSV**.
- **Modo projeto real:** analisa um projeto qualquer a partir de uma linha de falha ou de um stack trace, sem o benchmark.
- **Histórico (`--method-history`)** e **datas do relatório (`--fetch-report-dates`)**.

## Requisitos

Comuns: Python 3.10 ou superior, `git` e `pip install tree-sitter tree-sitter-java`.

**Defects4J:** Defects4J instalado e com `init.sh` executado (`--d4j-home` ou `$D4J_HOME`), além de Java 11 e Perl.

**GitBug-Java:** GitBug-Java instalado, com `gitbug-java setup` concluído (`--gitbug-home` ou `$GITBUG_HOME`), Docker em execução sem `sudo` e execução dentro do ambiente Python (Poetry) do GitBug-Java.

O modo projeto real não exige nenhum dos benchmarks.

## Uso

```bash
# um bug
python3 d4j_bug_info.py Math-1 --csv --trace
python3 gitbug_info.py jhy-jsoup-29be991198d3 --csv --trace

# com verificação de reprodução e código dos métodos
python3 gitbug_info.py jhy-jsoup-29be991198d3 --verify --with-source --output ./dados

# sorteio: 3 projetos e até 5 bugs de cada, em um CSV
python3 d4j_bug_info.py --draw --csv --n-projects 3 --n-bugs 5
python3 gitbug_info.py  --draw --csv --n-projects 3 --n-bugs 5 --min-bugs 5 --seed 7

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
| `--no-run` | Não executa testes: sem pilha e **sem método focal** |
| `--rerun` | Ignora os relatórios já coletados e executa de novo |
| `--timeout MIN` | Limite por execução, em minutos |
| `--min-bugs N` | Com `--draw`: só sorteia projetos com pelo menos N bugs |

## Saídas

- `<bug>.json`: dados completos (`schema_version` 1.0).
- `<bug>.csv`: com `--csv`; no sorteio, `draw_<semente>.csv`.
- `<bug>_trace.md`: com `--trace`.

Colunas do CSV resumido: `project`, `bug_id`, `buggy_commit`, `buggy_commit_date`, `fixed_commit`, `fixed_commit_date`, `focal_methods`, `focal_is_public`.

`focal_methods` e `focal_is_public` são listas separadas por vírgula, na mesma ordem. `focal_is_public` usa `1` para método público e `0` para os demais. As assinaturas têm vírgula seguida de espaço (`f(int, int)`); os métodos são separados por vírgula sem espaço.

## Observações

- **Tempo.** No GitBug-Java, a execução dos testes (`gitbug-java run`) é a etapa mais lenta: roda o workflow inteiro do projeto no Docker. Checkouts e relatórios são reaproveitados, então repetir o comando com a mesma `--seed` retoma de onde parou.
- **Bugs sem método focal.** Acontece quando a falha ocorre em método não alterado pela correção, quando o teste não falha na execução local ou com `--no-run`. O JSON explica o motivo em `focal_evidence`.
- **GitBug-Java: tamanho do sorteio.** Só dois projetos têm 20 ou mais bugs (de 55 projetos e 199 bugs); `--n-bugs` é um máximo por projeto.

## Estrutura do repositório

```
.
├── README.md
├── LICENSE
├── requirements.txt        # tree-sitter, tree-sitter-java
├── d4j_bug_info.py
├── gitbug_info.py
└── examples/               # exemplos de JSON, CSV e rastro
```

## Licença

Defina a licença do projeto (por exemplo, MIT) no arquivo `LICENSE`.
