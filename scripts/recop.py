#!/usr/bin/env python3
"""Utilitário do re-copilot (só biblioteca padrão): valida o modelo, gera as visões .md,
detecta mudanças nas fontes, mostra o painel e calcula o impacto pelo grafo.

Uso (a partir da raiz do projeto analisado):
    python3 <skill>/scripts/recop.py init <projeto>   # cria o esqueleto de .re/ (não sobrescreve)
    python3 <skill>/scripts/recop.py check            # integridade do modelo
    python3 <skill>/scripts/recop.py render           # gera .re/*.md a partir de .re/modelo/*.json
    python3 <skill>/scripts/recop.py lint             # lacunas de completude
    python3 <skill>/scripts/recop.py verificar [--docs entrega]  # números sem fonte, citações e IDs inválidos
    python3 <skill>/scripts/recop.py pares            # pares de requisitos a revisar: possível contradição
    python3 <skill>/scripts/recop.py ligacoes         # fontes citadas nas fontes e não registradas
    python3 <skill>/scripts/recop.py ver <arq> [--linhas 10-40]  # lê arquivo mascarando segredos e CPF
    python3 <skill>/scripts/recop.py status           # números do painel (JSON)
    python3 <skill>/scripts/recop.py fontes [--update] # novas/alteradas/removidas vs .re/fontes.json
    python3 <skill>/scripts/recop.py impacto RN-004 [RF-002 ...] [--depth 3]
    python3 <skill>/scripts/recop.py candidatos "texto da afirmação nova" [-n 8]
    python3 <skill>/scripts/recop.py baseline --nota "v1 validada"
    python3 <skill>/scripts/recop.py diff [B-001]       # o que mudou desde a baseline
    python3 <skill>/scripts/recop.py exportar jira|azure [--processo agile|scrum|basic] [--delta] [--saida arq.csv]
    python3 <skill>/scripts/recop.py pares --amplo [-n 60]   # todos os pares do mesmo tema, para julgar contradição de sentido
    python3 <skill>/scripts/recop.py vigiar [--hook] [--intervalo 60]  # fontes que mudaram e itens que as citam
    python3 <skill>/scripts/recop.py extrair <arq.docx|pptx|xlsx|csv> [--sistema SIS-01]  # transcreve para .re/extraidos
    python3 <skill>/scripts/recop.py esquema <dsn> [--sistema SIS-01]  # DDL de banco ao vivo (sqlite, postgresql, mysql)
    python3 <skill>/scripts/recop.py publicar jira|azure [--aplicar] [--delta]  # backlog via API (sem --aplicar: só o plano)
Opção global: --re <dir> (default: .re)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re as regex
import sys
import unicodedata
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

COLLECTIONS = ("requisitos", "elementos", "achados", "perguntas", "backlog", "mudancas")
PREFIXES = {
    "requisitos": ("RF-", "RNF-", "RN-"),
    "elementos": ("EL-",),
    "achados": ("DIV-", "GAR-", "RIS-", "APO-", "OPO-"),
    "perguntas": ("Q-",),
    "backlog": ("EP-", "FT-", "US-"),
    "mudancas": ("CR-",),
}
STATUS = {
    "requisitos": {"hipótese", "confirmado", "conflito", "validado", "alterado", "obsoleto", "descartado"},
    "achados": {"aberto", "tratado", "descartado"},
    "perguntas": {"aberta", "respondida", "cancelada"},
    "backlog": {"proposto", "pronto", "revisar", "descartado"},
    "mudancas": {"proposta", "aprovada", "rejeitada", "aplicada"},
}
REL_TYPES = {"deriva_de", "depende_de", "conflita_com", "complementa", "substitui", "detalha", "afeta", "implementado_em"}
# Campos que também são arestas do grafo (além de `rel`).
EDGE_FIELDS = {"pai": "detalha", "requisitos": "detalha", "relacionados": "afeta", "afetados": "afeta",
               "sistemas": "implementado_em", "gera": "afeta", "bloqueada_por": "depende_de", "dependencias": "depende_de"}


# ---------------------------------------------------------------- carga

def _walk(base: Path) -> list[Path]:
    """Arquivos sob `base`, entrando em pastas por symlink (fontes costumam ser ligadas, não copiadas)."""
    if base.is_file():
        return [base]
    found = []
    for folder, dirs, names in os.walk(base, followlinks=True):
        dirs[:] = [d for d in dirs if d not in {".git", "node_modules", ".venv"}]
        found += [Path(folder) / n for n in names]
    return sorted(p for p in found if p.is_file())


def init_projeto(re_dir: Path, projeto: str) -> list[str]:
    """Cria o esqueleto de `.re/` sem sobrescrever nada que já exista."""
    created = []
    for sub in ("modelo", "entrevistas", "mudancas", "baselines", "extraidos", "entregaveis/negocio", "entregaveis/tecnico",
                "entregaveis/backlog"):
        (re_dir / sub).mkdir(parents=True, exist_ok=True)
    for name in COLLECTIONS:
        path = re_dir / "modelo" / f"{name}.json"
        if not path.exists():
            path.write_text('{"itens": []}\n')
            created.append(str(path))
    defaults = {
        "fontes.json": {"sistemas": [], "fontes": [], "fora_do_escopo": []},
        "state.json": {"version": "2.0", "projeto": projeto, "fase": "escopo", "perfil_atual": None, "perfis": {},
                       "modo_rag": None, "baseline": None, "indice": None,
                       "proximo_id": {k: 1 for k in ("RF", "RNF", "RN", "EL", "DIV", "GAR", "RIS", "APO", "OPO", "Q", "EP", "FT", "US", "CR", "B")},
                       "atualizado_em": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
    }
    for name, content in defaults.items():
        path = re_dir / name
        if not path.exists():
            path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n")
            created.append(str(path))
    return created



def load(re_dir: Path) -> dict:
    model = {}
    for name in COLLECTIONS:
        path = re_dir / "modelo" / f"{name}.json"
        model[name] = json.loads(path.read_text())["itens"] if path.exists() else []
    fontes = re_dir / "fontes.json"
    model["fontes"] = json.loads(fontes.read_text()) if fontes.exists() else {"sistemas": [], "fontes": []}
    return model


def nodes(model: dict) -> dict[str, dict]:
    out = {item["id"]: item for name in COLLECTIONS for item in model[name]}
    out.update({s["id"]: s for s in model["fontes"].get("sistemas", [])})
    out.update({f["id"]: f for f in model["fontes"].get("fontes", [])})
    return out


def edges(model: dict) -> list[tuple[str, str, str]]:
    """(origem, tipo, destino) a partir de `rel` e dos campos de referência."""
    result = []
    for name in COLLECTIONS:
        for item in model[name]:
            for rel_type, targets in (item.get("rel") or {}).items():
                result += [(item["id"], rel_type, t) for t in targets]
            for field, rel_type in EDGE_FIELDS.items():
                value = item.get(field)
                for t in [value] if isinstance(value, str) else (value or []):
                    result.append((item["id"], rel_type, t))
            for t in item.get("fontes_id") or []:
                result.append((item["id"], "deriva_de", t))
    return result


# ---------------------------------------------------------------- check

def check(model: dict) -> list[str]:
    errors = []
    all_nodes = nodes(model)
    seen: set[str] = set()
    for name in COLLECTIONS:
        for item in model[name]:
            iid = item.get("id", "")
            if iid in seen:
                errors.append(f"{iid}: ID duplicado")
            seen.add(iid)
            if not iid.startswith(PREFIXES[name]):
                errors.append(f"{iid}: prefixo inválido para {name} (esperado {PREFIXES[name]})")
            status = item.get("status")
            if name in STATUS and status not in STATUS[name]:
                errors.append(f"{iid}: status '{status}' inválido (válidos: {sorted(STATUS[name])})")
            if name == "requisitos":
                if status in {"confirmado", "validado"} and not (item.get("fontes") or item.get("fontes_id")):
                    errors.append(f"{iid}: {status} sem fonte")
                if not item.get("enunciado"):
                    errors.append(f"{iid}: sem enunciado")
            for rel_type in (item.get("rel") or {}):
                if rel_type not in REL_TYPES:
                    errors.append(f"{iid}: tipo de relação desconhecido '{rel_type}'")
    for src, rel_type, dst in edges(model):
        if dst not in all_nodes:
            errors.append(f"{src}: {rel_type} → {dst} não existe")
    return errors


# ---------------------------------------------------------------- lint

TEMAS_TRANSVERSAIS = {
    "migração": ("migra", "carga inicial", "de-para", "legado"),
    "auditoria": ("auditoria", "trilha", "historico de alter"),
    "permissões": ("permiss", "perfil de acesso", "papeis", "autoriza"),
    "monitoramento": ("monitor", "alerta", "observab"),
    "falha de integração": ("falha", "reprocess", "indisponib", "retry"),
    "indicadores": ("indicador", "kpi", "painel", "dashboard", "relatorio"),
    "LGPD": ("lgpd", "dados pessoais", "consentimento", "privacidade"),
    "treinamento/transição": ("treinamento", "transicao", "convivencia", "capacita"),
}


def _plain(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", str(text).lower()) if not unicodedata.combining(ch))


def _refs_externas(text: str) -> int:
    """Quantos requisitos de outra documentação o texto referencia, contando intervalos (`x:RF.1 a x:RF.5`)."""
    ref = r"[a-z]{1,4}:[A-Z]{1,4}[.-]0*(\d+)"
    total = len(regex.findall(rf"\b{ref}", text))
    for a, b in regex.findall(rf"\b{ref}\s+a\s+{ref}", text):
        total += max(int(b) - int(a) - 1, 0)
    return total


def lint(model: dict, re_dir: Path | None = None) -> dict:
    """Lacunas que `check` não pega: o modelo é coerente, mas o conteúdo está incompleto ou defasado."""
    ativos = {"hipótese", "confirmado", "validado", "alterado"}
    reqs = [r for r in model["requisitos"] if r.get("status") in ativos]
    stories = [b for b in model["backlog"] if b["id"].startswith("US-") and b.get("status") != "descartado"]
    covered = {r for s in stories for r in s.get("requisitos") or []}
    edge = [(a, t, b) for a, t, b in edges(model)]
    linked_to_reqs = {a for a, _, b in edge if b.startswith(("RF-", "RNF-", "RN-"))} | \
                     {b for a, _, b in edge if a.startswith(("RF-", "RNF-", "RN-"))}
    achados_sem = [a["id"] for a in model["achados"]
                   if a.get("status") == "aberto" and not a["id"].startswith("APO-")
                   and not a.get("gera") and a["id"] not in linked_to_reqs]
    changed = {i for c in model["mudancas"] if c.get("status") == "aplicada" for i in c.get("afetados") or []}
    bag = _plain(" ".join(str(i.get(k, "")) for name in ("requisitos", "backlog") for i in model[name]
                          for k in ("titulo", "enunciado", "descricao")))
    rnf_sem_numero = [r["id"] for r in reqs if r["id"].startswith("RNF-")
                      and not regex.search(r"\d", str(r.get("enunciado", "")))]
    confirmados_sem_prova = [r["id"] for r in reqs if r.get("status") in {"confirmado", "validado"}
                             and all(str(f).startswith("hipótese") for f in (r.get("fontes") or ["hipótese"]))
                             and not r.get("fontes_id")]
    status_req = {r["id"]: r.get("status") for r in model["requisitos"]}
    confirmados = {i for i, st in status_req.items() if st in {"confirmado", "validado"}}
    com_pergunta = sorted({i for q in model["perguntas"] if q.get("status") == "aberta"
                           for i in q.get("relacionados") or [] if i in confirmados})
    citadas = {Path(str(f)).name for item in [x for n in ("requisitos", "elementos", "achados") for x in model[n]]
               for f in [_citation_file(c) for c in item.get("fontes") or []] if f}
    citadas |= {i for n in ("requisitos", "elementos", "achados") for x in model[n] for i in x.get("fontes_id") or []}
    fontes_ativas = [f for f in model["fontes"].get("fontes", []) if not f.get("removido_em")]
    if re_dir is not None and (re_dir / "extraidos").is_dir():
        # Citar uma transcrição conta para as fontes que ela declara ter lido.
        lidas = "\n".join(p.read_text(errors="replace") for p in (re_dir / "extraidos").rglob("*.md")
                          if p.name in citadas)
        citadas |= {Path(str(f.get("path"))).name for f in fontes_ativas if Path(str(f.get("path"))).name in lidas
                    or Path(str(f.get("path"))).stem in lidas}
    agrupados = [r["id"] for r in reqs if len(str(r.get("enunciado", "")).split()) > 60
                 or (_refs_externas(str(r.get("enunciado", ""))) > 3 and len(r.get("criterios_aceite") or []) <= 1)]
    return {
        "confirmados_com_pergunta_aberta": com_pergunta,
        "requisitos_agrupados_demais": agrupados,
        "fontes_sem_natureza": [f.get("id") for f in fontes_ativas if not f.get("natureza")],
        "fontes_sem_nenhum_item": [f.get("path") for f in fontes_ativas
                                   if Path(str(f.get("path"))).name not in citadas and f.get("id") not in citadas
                                   and Path(str(f.get("path"))).suffix.lower() not in {".png", ".jpg", ".jpeg"}
                                   and not f.get("sem_conteudo_relevante")],
        "historias_com_menos_de_2_criterios": [s["id"] for s in stories if len(s.get("criterios_aceite") or []) < 2],
        "historias_must_com_menos_de_3_criterios": [s["id"] for s in stories if s.get("prioridade") == "Must"
                                                    and len(s.get("criterios_aceite") or []) == 2],
        "historias_sem_requisito": [s["id"] for s in stories if not s.get("requisitos")],
        "requisitos_sem_historia": [r["id"] for r in reqs if r["id"] not in covered and not r["id"].startswith("RN-")],
        "requisitos_sem_criterio": [r["id"] for r in reqs if not r.get("criterios_aceite")],
        "rnf_sem_metrica": rnf_sem_numero,
        "historias_que_sao_decisao": [s["id"] for s in stories
                                      if regex.match(r"(?:decidir|definir|levantar|validar com|alinhar)\b", _plain(s.get("titulo", "")))],
        "confirmados_apoiados_so_em_hipotese": confirmados_sem_prova,
        "achados_abertos_sem_tratamento": achados_sem,
        "perguntas_abertas_ligadas_a_mudanca": [q["id"] for q in model["perguntas"] if q.get("status") == "aberta"
                                                 and set(q.get("relacionados") or []) & changed],
        "temas_transversais_ausentes": [t for t, marks in TEMAS_TRANSVERSAIS.items() if not any(m in bag for m in marks)],
    }


# ---------------------------------------------------------------- verificar

NUM_UNIT = regex.compile(
    r"(?:R\$\s*)?\d+(?:[.,]\d+)*\s*(?:%|ms\b|s\b|seg\w*|min\w*|h\b|horas?\b|dias?\b|semanas?\b|meses\b|m[eê]s\b|anos?\b)"
    r"|R\$\s*\d+(?:[.,]\d+)*|\b\d{3,}(?:[.,]\d+)*\b",
    regex.I,
)
CODE = regex.compile(r"\b[A-Za-z]{1,6}[-_]\d+\b")
# IDs do modelo têm 3 ou 4 dígitos; "RF-39" ou "Q-05" vêm de outra documentação e não são acusados.
MODEL_ID = regex.compile(r"\b(?:RF|RNF|RN|EL|DIV|GAR|RIS|APO|OPO|Q|EP|FT|US|CR)-\d{3,4}\b")
FILE_REF = regex.compile(r"(?<![\w*-])[\w./][\w./-]*\.(?:sql|csv|pdf|txt|docx|xlsx|drawio|bpmn)\b")


def _number(value: str) -> str:
    """Forma canônica: `1.820,00` e `1820` viram `1820`; `99,5` vira `99.5`."""
    digits = value.strip()
    if "," in digits and "." in digits:
        digits = digits.replace(".", "").replace(",", ".")
    elif "," in digits:
        digits = digits.replace(",", ".")
    elif regex.fullmatch(r"\d{1,3}(?:\.\d{3})+", digits):
        digits = digits.replace(".", "")
    return digits[:-3] if digits.endswith(".00") else digits.rstrip("0").rstrip(".") if "." in digits else digits


def _unit(fragment: str) -> str:
    """Classe da unidade de um valor: número sem unidade não confirma valor com unidade."""
    low = fragment.lower()
    if "%" in low:
        return "%"
    if "r$" in low:
        return "R$"
    for pattern, name in ((r"\d\s*ms\b", "ms"), (r"\d\s*(?:s\b|seg)", "s"), (r"\d\s*min", "min"), (r"\d\s*(?:h\b|hora)", "h"),
                          (r"\d\s*dia", "dia"), (r"\d\s*semana", "semana"), (r"\d\s*m[eê]s|\d\s*meses", "mes"), (r"\d\s*ano", "ano")):
        if regex.search(pattern, low):
            return name
    return ""


def _values_in(text: str) -> set[tuple[str, str]]:
    """Pares (número, unidade) do texto; números de 3 ou mais dígitos valem também sem unidade."""
    clean = CODE.sub(" ", text)
    values = set()
    for match in NUM_UNIT.finditer(clean):
        fragment = match.group(0)
        number = _number(regex.search(r"\d+(?:[.,]\d+)*", fragment).group(0))
        values.add((number, _unit(fragment)))
        if len(number.split(".")[0]) >= 3:
            values.add((number, ""))
    return values


def _evidence_text(re_dir: Path, model: dict) -> str:
    """Tudo o que conta como evidência: fontes, transcrições, entrevistas e o escopo. Entregáveis não contam."""
    root = re_dir.parent
    paths = [root / f["path"] for f in model["fontes"].get("fontes", []) if f.get("path") and not f.get("removido_em")]
    for sistema in model["fontes"].get("sistemas", []):
        for folder in sistema.get("pastas", []):
            base = root / folder
            if base.is_dir():
                paths += _walk(base)
    for extra in ("entrevistas", "extraidos"):
        if (re_dir / extra).is_dir():
            paths += _walk(re_dir / extra)
    paths.append(re_dir / "escopo.md")
    chunks = []
    for path in set(paths):
        if path.is_file() and path.suffix.lower() in {".md", ".txt", ".sql", ".csv", ".xml", ".bpmn", ".drawio", ".json"}:
            chunks.append(path.read_text(errors="replace"))
    answers = [str(q.get("resposta")) for q in model["perguntas"] if q.get("resposta")]
    return "\n".join(chunks + answers)


def verificar(re_dir: Path, model: dict, docs: Path | None = None) -> dict:
    """Checagens objetivas contra as fontes. O modelo pode errar; estas regras não se convencem."""
    evidence = _evidence_text(re_dir, model)
    known_values = _values_in(evidence)
    known_files = {"escopo.md"}
    root = re_dir.parent
    for extra in ("extraidos", "entrevistas"):
        if (re_dir / extra).is_dir():
            known_files |= {p.name for p in _walk(re_dir / extra)}
    for f in model["fontes"].get("fontes", []):
        if f.get("path"):
            known_files.add(Path(f["path"]).name)
    for sistema in model["fontes"].get("sistemas", []):
        for folder in sistema.get("pastas", []):
            if (root / folder).is_dir():
                known_files |= {p.name for p in _walk(root / folder)}
    numeros, citacoes = [], []
    ids_perguntas = {q["id"] for q in model["perguntas"]}
    confirmed = {"confirmado", "validado", "alterado"}
    for r in model["requisitos"]:
        if r.get("status") in confirmed:
            text = CODE.sub(" ", str(r.get("enunciado", "")))
            for match in NUM_UNIT.finditer(text):
                hit = match.group(0)
                number = _number(regex.search(r"\d+(?:[.,]\d+)*", hit).group(0))
                if (number, _unit(hit)) not in known_values:
                    numeros.append({"id": r["id"], "valor": hit.strip()})
            if "[hipótese" in str(r.get("enunciado", "")).lower():
                numeros.append({"id": r["id"], "valor": "enunciado com hipótese em item confirmado"})
    for name in ("requisitos", "achados", "elementos"):
        for item in model[name]:
            for c in item.get("fontes") or []:
                c = str(c)
                f = _citation_file(c)
                if f and Path(f).name not in known_files:
                    citacoes.append({"id": item["id"], "citacao": c, "problema": "arquivo não registrado"})
                sql = regex.match(r"sql:\s*([^:]+?\.[A-Za-z0-9]{1,5}):\s*(\S+)", c)
                if sql and Path(sql.group(1)).name in known_files and sql.group(2).rsplit(".", 1)[-1] not in evidence:
                    citacoes.append({"id": item["id"], "citacao": c, "problema": "objeto não encontrado"})
                ent = regex.match(r"entrevista:\s*\S+\s+(Q-\d+)", c)
                if ent and ent.group(1) not in ids_perguntas:
                    citacoes.append({"id": item["id"], "citacao": c, "problema": "pergunta inexistente"})
    natureza = {Path(str(f.get("path"))).name: f.get("natureza") for f in model["fontes"].get("fontes", [])}
    perguntas = {q["id"]: q for q in model["perguntas"]}
    sem_relacao = []
    sem_autoridade = []
    for r in model["requisitos"]:
        if r.get("status") not in {"confirmado", "validado"}:
            continue
        citacoes_r = [str(c) for c in r.get("fontes") or []]
        humana = any(c.startswith(("entrevista:", "decisao:")) for c in citacoes_r)
        termos_r = {w[:5] for w in _tokens(f"{r.get('titulo', '')} {r.get('enunciado', '')}")}
        for c in citacoes_r:
            ent = regex.match(r"entrevista:\s*\S+\s+(Q-\d+)", c)
            q = perguntas.get(ent.group(1)) if ent else None
            if q and not ({w[:5] for w in _tokens(f"{q.get('pergunta', '')} {q.get('resposta', '')}")} & termos_r):
                sem_relacao.append({"id": r["id"], "citacao": c})
        tipos = {natureza.get(Path(f).name, "vigente") for f in map(_citation_file, citacoes_r) if f}
        if not humana and tipos and tipos <= {"proposta", "legado"}:
            sem_autoridade.append({"id": r["id"], "naturezas": sorted(tipos)})
    reqs = {r["id"]: r for r in model["requisitos"]}
    historias_hipotese = [
        b["id"] for b in model["backlog"]
        if b["id"].startswith("US-") and b.get("status") != "descartado"
        and any(reqs.get(r, {}).get("status") == "hipótese" for r in b.get("requisitos") or [])
        and "hipotese" not in (b.get("labels") or [])
    ]
    div_sem_checagem = [a["id"] for a in model["achados"] if a["id"].startswith("DIV-") and a.get("status") != "descartado"
                        and not all((a.get("checagem") or {}).get(k) for k in ("vigencia", "abrangencia", "definicao"))]
    report = {
        "numeros_sem_fonte_em_confirmados": numeros,
        "citacoes_invalidas": citacoes,
        "confirmados_sem_decisao_ou_norma": sem_autoridade,
        "citacao_humana_sem_relacao_com_o_requisito": sem_relacao,
        "historias_de_hipotese_sem_label": historias_hipotese,
        "divergencias_sem_checagem_de_falso_positivo": div_sem_checagem,
        # Pendência, não erro de redação: decida pelo CR antes da próxima baseline.
        "requisitos_em_conflito": [r["id"] for r in model["requisitos"] if r.get("status") == "conflito"],
    }
    if docs is not None:
        all_ids = set(nodes(model))
        ids_ruins, arquivos_ruins = {}, {}
        for path in sorted(docs.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in {".md", ".csv"} or path.name in {"respostas.md"}:
                continue
            text = path.read_text(errors="replace")
            bad = sorted(set(MODEL_ID.findall(text)) - all_ids)
            if bad:
                ids_ruins[path.name] = bad
            refs = sorted(r for r in {m.rsplit("/", 1)[-1] for m in FILE_REF.findall(text)} - known_files
                          - {p.name for p in docs.rglob("*") if p.is_file()} if not r.endswith("-delta.csv"))
            if refs:
                arquivos_ruins[path.name] = refs
        sensiveis = {}
        for path in [p for p in docs.rglob("*") if p.is_file() and p.suffix.lower() in {".md", ".csv", ".json"}] + \
                [p for p in (re_dir / "modelo").glob("*.json")]:
            found = achar_sensiveis(path.read_text(errors="replace"))
            if found:
                sensiveis[path.name] = found
        report["dados_sensiveis"] = sensiveis
        report["ids_inexistentes_nos_documentos"] = ids_ruins
        report["arquivos_inexistentes_nos_documentos"] = arquivos_ruins
    return report


# ---------------------------------------------------------------- sensíveis, pares, ligações

SENSITIVE_FILES = regex.compile(r"(^|/)(\.env[^/]*|credentials\.json|google-services\.json|GoogleService-Info\.plist|"
                                r"id_rsa[^/]*|[^/]*\.(pem|key|p12|pfx|jks|keystore))$", regex.I)
SECRET_PATTERNS = (
    ("jwt", regex.compile(r"\beyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+){0,2}")),
    ("bearer", regex.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", regex.I)),
    ("chave_privada", regex.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws", regex.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("url_com_token", regex.compile(r"[?&](?:magic_link|token|access_token|api_key|apikey|key|secret|sig)=[^\s&\"')]+", regex.I)),
    ("credencial", regex.compile(r"(?i)\b(?:password|passwd|senha|secret|api[_-]?key|token|auth[_-]?token)\b[\"']?\s*[:=]\s*[\"']?[^\s\"',;]{4,}")),
    ("cpf", regex.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b")),
    ("cnpj", regex.compile(r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b")),
)


def achar_sensiveis(text: str) -> dict[str, int]:
    """Quantidade por tipo, sem nunca devolver o valor encontrado."""
    return {name: n for name, pat in SECRET_PATTERNS if (n := len(pat.findall(text)))}


def mascarar(text: str) -> str:
    for name, pat in SECRET_PATTERNS:
        text = pat.sub(f"[{name} oculto]", text)
    # Valores longos entre aspas, típicos de tokens: não dependem de nome de campo.
    return regex.sub(r"([\"'])[A-Za-z0-9+/_=.-]{32,}\1", r"\1[valor longo oculto]\1", text)


def ver_arquivo(path: Path, linhas: str | None = None) -> str:
    if SENSITIVE_FILES.search(str(path)):
        raise SystemExit(f"recusado: {path.name} é arquivo de credenciais")
    lines = path.read_text(errors="replace").splitlines()
    start, end = 1, len(lines)
    if linhas:
        a, _, b = linhas.partition("-")
        start, end = int(a), int(b or a)
    return "\n".join(f"{n}: {mascarar(lines[n - 1])}" for n in range(max(start, 1), min(end, len(lines)) + 1))


EXCLUSIVOS = {"so", "somente", "apenas", "exclusivo", "exclusivamente", "unico"}
RESTRITIVOS = EXCLUSIVOS | {"nunca", "proibido", "vedado", "obrigatorio", "exige", "impede", "bloqueia"}
PERMISSIVOS = {"publico", "publica", "qualquer", "livre", "opcional", "sem", "aberto", "aberta", "dispensa", "todos", "permite"}
NEGLIGENCIAVEIS = {"deve", "permitir", "usuario", "dados", "novo", "app", "aplicativo", "site",
                   "confirmar", "proposto", "valor", "hipotese", "rnf", "atual", "regra", "regras"}


def pares_revisar(model: dict, limite: int = 40, por_regra_max: int = 4) -> list[dict]:
    """Candidatos a contradição: mesmo tema com linguagem restritiva de um lado e permissiva do outro.

    Só levanta pares; quem decide é o agente, registrando `rel.conflita_com` ou descartando.
    """
    ativos = [r for r in model["requisitos"] if r.get("status") not in {"descartado", "obsoleto"}]
    bags = {}
    for r in ativos:
        plain = _plain(f"{r.get('titulo', '')} {r.get('enunciado', '')}")
        words = set(regex.findall(r"[a-z0-9]+", plain))
        bags[r["id"]] = (words, _tokens(plain) - RESTRITIVOS - PERMISSIVOS - NEGLIGENCIAVEIS)
    ja = {(r["id"], d) for r in ativos for d in (r.get("rel") or {}).get("conflita_com", [])}
    # Termo raro pesa mais: "pagar" diz mais sobre o tema do que "sistema".
    freq: dict[str, int] = {}
    for _, t in bags.values():
        for radical in {w[:4] for w in t}:
            freq[radical] = freq.get(radical, 0) + 1
    pares = []
    por_regra: dict[str, list[dict]] = {}
    for i, a in enumerate(ativos):
        for b in ativos[i + 1:]:
            if (a["id"], b["id"]) in ja or (b["id"], a["id"]) in ja:
                continue
            wa, ta = bags[a["id"]]
            wb, tb = bags[b["id"]]
            comuns = ta & tb
            radicais = {w[:4] for w in ta} & {w[:4] for w in tb}
            excl = (wa & EXCLUSIVOS) if not (wb & EXCLUSIVOS) else (wb & EXCLUSIVOS) if not (wa & EXCLUSIVOS) else set()
            oposto = (wa & RESTRITIVOS and wb & PERMISSIVOS) or (wb & RESTRITIVOS and wa & PERMISSIVOS)
            numeros = _numbers(a) != _numbers(b) and _numbers(a) and _numbers(b)
            peso = round(sum(1 / freq[w] for w in radicais), 3)
            item = {"a": a["id"], "b": b["id"], "termos": sorted(comuns or radicais), "pontos": peso}
            if len(comuns) >= 2 and (oposto or numeros):
                pares.append({**item, "motivo": "polaridade oposta" if oposto else "valores diferentes"})
            elif excl and radicais:
                regra = a["id"] if wa & EXCLUSIVOS else b["id"]
                por_regra.setdefault(regra, []).append({**item, "motivo": "regra de exclusividade × item do mesmo tema"})
    # Cada regra de exclusividade traz só os itens mais próximos, para não dominar a lista.
    for grupo in por_regra.values():
        pares += sorted(grupo, key=lambda x: -x["pontos"])[:por_regra_max]
    return sorted(pares, key=lambda x: -x["pontos"])[:limite]


def _numbers(req: dict) -> set[str]:
    return {m.group(0) for m in NUM_UNIT.finditer(CODE.sub(" ", str(req.get("enunciado", ""))))}


WIKILINK = regex.compile(r"!?\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
MDLINK = regex.compile(r"\]\((?!https?:|mailto:|#)([^)\s]+\.(?:md|sql|csv|pdf|txt))\)")
SKIP_LINK = regex.compile(r"\.(png|jpe?g|gif|webp|svg|fdb)$", regex.I)


def ligacoes(re_dir: Path, model: dict) -> list[dict]:
    """Notas e arquivos citados nas fontes que não estão registrados. URLs ficam de fora: podem conter segredos."""
    root = re_dir.parent
    ativos = [f for f in model["fontes"].get("fontes", []) if not f.get("removido_em")]
    conhecidos = {Path(str(f.get("path"))).stem.lower() for f in ativos}
    ignorar = {str(x).lower() for x in model["fontes"].get("fora_do_escopo", [])}
    citados: dict[str, set[str]] = {}
    for fonte in ativos:
        path = root / str(fonte.get("path"))
        if not path.is_file() or path.suffix.lower() != ".md":
            continue
        text = path.read_text(errors="replace")
        for link in WIKILINK.findall(text) + MDLINK.findall(text):
            name = link.strip().rstrip("\\")
            if SKIP_LINK.search(name):
                continue
            stem = Path(name).stem.lower()
            if stem not in conhecidos and stem not in ignorar:
                citados.setdefault(name, set()).add(path.name)
    return [{"citado": k, "em": sorted(v)} for k, v in sorted(citados.items(), key=lambda kv: (-len(kv[1]), kv[0]))]


# ---------------------------------------------------------------- render

def _cell(value) -> str:
    if isinstance(value, list):
        value = ", ".join(map(str, value))
    return str(value if value not in (None, "") else "—").replace("|", "\\|").replace("\n", " ")


def _table(headers: list[str], rows: list[list]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def render_requisitos(model: dict) -> str:
    groups = (("RF-", "Requisitos funcionais"), ("RNF-", "Requisitos não funcionais"), ("RN-", "Regras de negócio"))
    out = ["# Requisitos", "", "> Gerado por `recop.py render` a partir de `.re/modelo/requisitos.json`. Não edite à mão.", ""]
    for prefix, title in groups:
        items = [r for r in model["requisitos"] if r["id"].startswith(prefix)]
        out += [f"## {title}", ""]
        for r in items:
            out += [f"### {r['id']} — {r.get('titulo', '')} (v{r.get('versao', 1)})", "",
                    f"- **Enunciado:** {r.get('enunciado', '')}"]
            for label, key in (("Categoria", "categoria"), ("Prioridade", "prioridade"), ("Status", "status"),
                               ("Fontes", "fontes"), ("Perfis", "perfis")):
                if r.get(key):
                    out.append(f"- **{label}:** {_cell(r[key])}")
            for rel_type, targets in (r.get("rel") or {}).items():
                out.append(f"- **{rel_type.replace('_', ' ')}:** {', '.join(targets)}")
            if r.get("criterios_aceite"):
                out.append("- **Critérios de aceite:**")
                out += [f"  - {c}" for c in r["criterios_aceite"]]
            if r.get("historico"):
                out.append("- **Histórico:** " + "; ".join(
                    f"v{h.get('versao', '?')} {h.get('data', '')} {h.get('mudanca', '')} {h.get('nota', '')}".strip()
                    for h in r["historico"]))
            out.append("")
        if not items:
            out += ["_Nenhum._", ""]
    return "\n".join(out)


def render_perguntas(model: dict) -> str:
    rows = [[q["id"], q.get("pergunta"), q.get("responsavel"), q.get("origem"), q.get("relacionados"), q.get("status")]
            for q in model["perguntas"] if q.get("status") == "aberta"]
    return "# Perguntas abertas\n\n" + _table(["ID", "Pergunta", "Responsável", "Origem", "Relacionado", "Status"], rows) + "\n"


def render_achados(model: dict) -> str:
    out = ["# Achados do diagnóstico", ""]
    for prefix, title in (("DIV-", "Divergências"), ("GAR-", "Gargalos"), ("RIS-", "Riscos"),
                          ("APO-", "Pontos de apoio"), ("OPO-", "Oportunidades")):
        rows = [[a["id"], a.get("titulo"), a.get("sistemas"), a.get("severidade"), a.get("fontes"), a.get("status"),
                 a.get("gera")] for a in model["achados"] if a["id"].startswith(prefix)]
        out += [f"## {title}", "", _table(["ID", "Achado", "Sistemas", "Severidade", "Fontes", "Status", "Gera"], rows), ""]
    return "\n".join(out)


def render_backlog(model: dict) -> str:
    by_parent: dict[str | None, list[dict]] = {}
    for item in model["backlog"]:
        by_parent.setdefault(item.get("pai"), []).append(item)
    out = ["# Backlog", ""]

    def walk(parent: str | None, depth: int) -> None:
        for item in by_parent.get(parent, []):
            marca = " [hipótese]" if "hipotese" in (item.get("labels") or []) else ""
            out.append(f"{'#' * min(depth + 2, 4)} {item['id']} — {item.get('titulo', '')}{marca} [{item.get('status')}]")
            out.append("")
            if item.get("descricao"):
                out.extend([item["descricao"], ""])
            meta = [f"Prioridade: {item['prioridade']}" if item.get("prioridade") else None,
                    f"Requisitos: {', '.join(item['requisitos'])}" if item.get("requisitos") else None,
                    f"Estimativa: {item['estimativa']}" if item.get("estimativa") else None,
                    f"Depende de: {', '.join(item['dependencias'])}" if item.get("dependencias") else None,
                    f"Bloqueada por: {', '.join(item['bloqueada_por'])}" if item.get("bloqueada_por") else None]
            if any(meta):
                out.extend([" · ".join(m for m in meta if m), ""])
            if item.get("criterios_aceite"):
                out.extend([f"- {c}" for c in item["criterios_aceite"]] + [""])
            walk(item["id"], depth + 1)

    walk(None, 0)
    return "\n".join(out)


def _citation_file(citation: str) -> str | None:
    """Arquivo de uma citação `doc:SIS-01/a.md#2` ou `sql:SIS-01/a.sql:objeto` (None para outros tipos)."""
    texto = str(citation)
    # O nome pode ter espaço (notas do Obsidian, por exemplo): vai até a extensão, antes de `#`, `:` ou do fim.
    match = regex.match(r"(?:doc|sql):\s*([^#:]+?\.[A-Za-z0-9]{1,5})(?=$|[#:\s,;)])", texto)
    if match:
        return match.group(1)
    match = regex.match(r"(?:doc|sql):\s*([^#:\s]+)", texto)
    return match.group(1) if match else None


def render_rastreabilidade(model: dict) -> str:
    """Matrizes geradas do modelo: sempre coerentes entre si, sem depender de redação manual."""
    all_edges = edges(model)
    achado_prefix = {"DIV", "GAR", "RIS", "APO", "OPO"}
    stories = [b for b in model["backlog"] if b["id"].startswith("US-") and b.get("status") != "descartado"]
    by_req: dict[str, list[str]] = {}
    for story in stories:
        for r in story.get("requisitos") or []:
            by_req.setdefault(r, []).append(story["id"])
    ids_req = {r["id"] for r in model["requisitos"]}
    def achados_de(rid: str) -> list[str]:
        return sorted({d for a, _, d in all_edges if a == rid and d.split("-")[0] in achado_prefix}
                      | {a for a, _, d in all_edges if d == rid and a.split("-")[0] in achado_prefix})

    out = ["# Matriz de rastreabilidade", "", "> Gerado por `recop.py render`. Não edite à mão.", ""]
    rows = [[r["id"], r.get("status"), (r.get("fontes") or []) + (r.get("fontes_id") or []), r.get("sistemas"),
             achados_de(r["id"]), sorted(by_req.get(r["id"], [])), r.get("perfis"), (r.get("rel") or {}).get("depende_de")]
            for r in model["requisitos"]]
    out += ["## 1. Requisito → fontes → backlog", "",
            _table(["Requisito", "Status", "Fontes", "Sistemas", "Achados", "Histórias", "Perfis", "Depende de"], rows), ""]
    rows = [[s_["id"], s_.get("titulo"), s_.get("requisitos"), s_.get("pai"), s_.get("bloqueada_por"), s_.get("status")] for s_ in stories]
    out += ["## 2. História → requisito → pendência", "",
            _table(["História", "Título", "Requisitos", "Pai", "Bloqueada por", "Status"], rows), ""]
    per_file: dict[str, list[str]] = {}
    for r in model["requisitos"]:
        for c in r.get("fontes") or []:
            f = _citation_file(c)
            if f:
                per_file.setdefault(f, []).append(r["id"])
    rows = [[f, sorted(set(v))] for f, v in sorted(per_file.items())]
    cited = {f.rsplit("/", 1)[-1] for f in per_file}
    sem_uso = [f.get("path") for f in model["fontes"].get("fontes", []) if Path(str(f.get("path"))).name not in cited
               and not f.get("removido_em")]
    out += ["## 3. Fonte → requisitos", "", _table(["Fonte", "Requisitos"], rows), "",
            f"**Fontes sem nenhum requisito:** {', '.join(map(str, sem_uso)) or 'nenhuma'}", ""]
    def tratamento(a: dict) -> list[str]:
        linked = {d for x, _, d in all_edges if x == a["id"]} | {x for x, _, d in all_edges if d == a["id"]}
        return sorted(i for i in linked if not i.startswith(("SIS-", "F-", "EL-")))
    rows = [[a["id"], a.get("titulo"), a.get("sistemas"), a.get("status"), tratamento(a)]
            for a in model["achados"] if a["id"].startswith("DIV-")]
    out += ["## 4. Divergência → tratamento", "", _table(["Divergência", "Título", "Sistemas", "Status", "Tratamento"], rows), ""]
    rows = []
    for a in model["achados"]:
        if a["id"].startswith("RIS-"):
            reqs = [i for i in tratamento(a) if i in ids_req]
            hist = sorted({h for r in reqs for h in by_req.get(r, [])})
            rows.append([a["id"], a.get("titulo"), a.get("severidade"), reqs, hist])
    out += ["## 5. Risco → requisitos → histórias", "", _table(["Risco", "Título", "Severidade", "Requisitos", "Histórias"], rows), ""]
    gerados = {q["id"]: sorted({x for x, _, d in all_edges if d == q["id"]}) for q in model["perguntas"]}
    rows = [[q["id"], q.get("pergunta"), q.get("responsavel"), q.get("status"), q.get("resposta"),
             sorted(set(q.get("relacionados") or []) | set(gerados.get(q["id"], [])))] for q in model["perguntas"]]
    out += ["## 6. Pergunta → resposta → itens", "", _table(["Pergunta", "Texto", "Responsável", "Status", "Resposta", "Itens"], rows), ""]
    abertas = [q for q in model["perguntas"] if q.get("status") == "aberta"]
    rows = [[q["id"], q.get("pergunta"), q.get("responsavel"),
             sorted(s_["id"] for s_ in stories if q["id"] in (s_.get("bloqueada_por") or []))] for q in abertas]
    out += ["## 7. Pendência → histórias bloqueadas", "", _table(["Pergunta", "Texto", "Responsável", "Histórias"], rows), ""]
    rows = [[c["id"], c.get("titulo"), c.get("classe"), c.get("status"), c.get("afetados")] for c in model["mudancas"]]
    out += ["## 8. Mudança → impacto", "", _table(["CR", "Título", "Classe", "Status", "Itens afetados"], rows), ""]
    orphans = [r["id"] for r in model["requisitos"] if not (r.get("fontes") or r.get("fontes_id"))
               and r.get("status") not in {"descartado", "obsoleto"}]
    no_story = [r["id"] for r in model["requisitos"] if r.get("status") in {"confirmado", "validado"}
                and r["id"] not in by_req]
    out += [f"**Sem fonte (órfãos):** {', '.join(orphans) or 'nenhum'}", "",
            f"**Confirmados/validados sem história direta:** {', '.join(no_story) or 'nenhum'}", ""]
    return "\n".join(out)


def render_cenarios(model: dict) -> str:
    """Catálogo de cenários de teste a partir dos critérios de aceite do backlog e dos requisitos."""
    rows = []
    for item in model["backlog"] + model["requisitos"]:
        if item.get("status") in {"descartado", "obsoleto"}:
            continue
        for n, criterion in enumerate(item.get("criterios_aceite") or [], start=1):
            rows.append([f"{item['id']}.{n}", item.get("titulo"), criterion, item.get("requisitos") or item["id"]])
    return "# Cenários de teste\n\n> Gerado dos critérios de aceite por `recop.py render`.\n\n" + \
        _table(["Cenário", "Item", "Critério", "Requisitos"], rows) + "\n"


def render(re_dir: Path, model: dict) -> list[Path]:
    views = {"requisitos.md": render_requisitos, "perguntas-abertas.md": render_perguntas,
             "achados.md": render_achados, "backlog.md": render_backlog, "rastreabilidade.md": render_rastreabilidade,
             "cenarios.md": render_cenarios}
    written = []
    for filename, fn in views.items():
        path = re_dir / filename
        path.write_text(fn(model))
        written.append(path)
    return written


# ---------------------------------------------------------------- status

def status(re_dir: Path, model: dict) -> dict:
    def count(items, key="status"):
        out: dict[str, int] = {}
        for i in items:
            out[i.get(key)] = out.get(i.get(key), 0) + 1
        return out

    state_path = re_dir / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    return {
        "projeto": state.get("projeto"), "fase": state.get("fase"), "baseline": state.get("baseline"),
        "requisitos": count(model["requisitos"]), "achados": count(model["achados"]),
        "perguntas_abertas": sum(1 for q in model["perguntas"] if q.get("status") == "aberta"),
        "backlog": count(model["backlog"]), "mudancas": count(model["mudancas"]),
        "sistemas": len(model["fontes"].get("sistemas", [])), "fontes": len(model["fontes"].get("fontes", [])),
        "perfis": state.get("perfis", {}),
    }


# ---------------------------------------------------------------- fontes

def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def scan_fontes(re_dir: Path, update: bool) -> dict:
    """Compara os arquivos sob as pastas de cada sistema (`sistemas[].pastas`) com `fontes[]`."""
    path = re_dir / "fontes.json"
    data = json.loads(path.read_text()) if path.exists() else {"sistemas": [], "fontes": []}
    root = re_dir.parent
    known = {f["path"]: f for f in data["fontes"]}
    found: dict[str, tuple[str, str]] = {}
    for sistema in data["sistemas"]:
        for folder in sistema.get("pastas", []):
            base = root / folder
            files = [base] if base.is_file() else _walk(base)
            for f in files:
                found[str(f.relative_to(root))] = (sistema["id"], sha256(f))
    novas = sorted(p for p in found if p not in known)
    alteradas = sorted(p for p in found if p in known and known[p].get("sha256") != found[p][1])
    removidas = sorted(p for p in known if p not in found)
    if update:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        next_n = max([int(f["id"].split("-")[1]) for f in data["fontes"]] or [0]) + 1
        for p in novas:
            data["fontes"].append({"id": f"F-{next_n:03d}", "sistema": found[p][0], "path": p, "tipo": _tipo(p),
                                   "sha256": found[p][1], "registrado_em": now})
            next_n += 1
        for f in data["fontes"]:
            if f["path"] in alteradas:
                f["sha256"] = found[f["path"]][1]
                f["alterado_em"] = now
            if f["path"] in removidas:
                f["removido_em"] = now
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    imagens = [p for p in found if Path(p).suffix.lower() in IMAGENS]
    # O limite do modo direto (rag.md) é de texto: imagens são lidas uma a uma e transcritas.
    tamanho = sum((root / p).stat().st_size for p in found if p not in imagens) // 1024
    return {"novas": novas, "alteradas": alteradas, "removidas": removidas, "atualizado": update, "tamanho_kb": tamanho,
            "imagens": len(imagens)}


IMAGENS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}


def _tipo(path: str) -> str:
    suffix = Path(path).suffix.lower()
    return {".sql": "ddl", ".bpmn": "processo", ".drawio": "processo", ".csv": "planilha", ".xlsx": "planilha",
            ".png": "erd", ".jpg": "erd", ".jpeg": "erd"}.get(suffix, "documento")


# ---------------------------------------------------------------- impacto

def impacto(model: dict, start: str, depth: int) -> dict:
    """Busca em largura nas duas direções do grafo; devolve os nós alcançados por distância.

    Sistemas (SIS-) e fontes (F-) entram no resultado mas não são expandidos: são hubs que
    ligariam tudo a tudo.
    """
    all_nodes = nodes(model)
    if start not in all_nodes:
        raise SystemExit(f"{start} não existe no modelo")
    adj: dict[str, list[tuple[str, str]]] = {}
    for src, rel_type, dst in edges(model):
        adj.setdefault(src, []).append((dst, rel_type))
        adj.setdefault(dst, []).append((src, f"{rel_type}⁻¹"))
    dist = {start: 0}
    via: dict[str, str] = {}
    queue = deque([start])
    while queue:
        cur = queue.popleft()
        if dist[cur] >= depth or (cur != start and cur.startswith(("SIS-", "F-"))):
            continue
        for nxt, rel_type in adj.get(cur, []):
            if nxt not in dist:
                dist[nxt] = dist[cur] + 1
                via[nxt] = f"{cur} —{rel_type}→ {nxt}"
                queue.append(nxt)
    afetados = [{"id": n, "distancia": d, "via": via[n],
                 "titulo": all_nodes.get(n, {}).get("titulo") or all_nodes.get(n, {}).get("nome") or all_nodes.get(n, {}).get("path"),
                 "status": all_nodes.get(n, {}).get("status")}
                for n, d in sorted(dist.items(), key=lambda kv: (kv[1], kv[0])) if n != start]
    return {"origem": start, "profundidade": depth, "afetados": afetados}


def impacto_multi(model: dict, starts: list[str], depth: int) -> dict:
    """União do impacto de vários itens: mantém a menor distância de cada nó alcançado."""
    best: dict[str, dict] = {}
    for start in starts:
        for item in impacto(model, start, depth)["afetados"]:
            if item["id"] not in starts and (item["id"] not in best or item["distancia"] < best[item["id"]]["distancia"]):
                best[item["id"]] = item
    afetados = sorted(best.values(), key=lambda a: (a["distancia"], a["id"]))
    return {"origem": starts, "profundidade": depth, "afetados": afetados}


# ---------------------------------------------------------------- candidatos

STOPWORDS = set("""a o as os um uma de da do das dos em no na nos nas para por com sem que e ou se ao aos à às é ser
sistema deve deverá pode foi são como mais menos sobre entre quando qual quais este esta esse essa isso já não""".split())


def _tokens(text: str) -> set[str]:
    plain = unicodedata.normalize("NFKD", str(text).lower())
    plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
    return {t for t in regex.findall(r"[a-z0-9%]+", plain) if len(t) > 1 and t not in STOPWORDS}


def candidatos(model: dict, texto: str, n: int = 8) -> list[dict]:
    """Itens do modelo mais parecidos com uma afirmação nova (entrada do classificador).

    Só ordena por sobreposição de termos; decidir a classe é papel do agente, que lê os itens.
    """
    query = _tokens(texto)
    scored = []
    for name in ("requisitos", "elementos", "achados", "perguntas", "backlog"):
        for item in model[name]:
            if item.get("status") in {"descartado", "cancelada"}:
                continue
            fields = [item.get(k) for k in ("titulo", "nome", "enunciado", "descricao", "pergunta", "resposta")]
            bag = _tokens(" ".join(str(f) for f in fields if f) + " " + " ".join(item.get("criterios_aceite") or []))
            common = query & bag
            # Mesmo radical conta metade: aproxima "pagar" de "pagamento" sem igualar palavras diferentes.
            parcial = {q for q in query - common if len(q) >= 4 and any(b[:4] == q[:4] for b in bag)}
            if common or parcial:
                scored.append({"id": item["id"], "titulo": item.get("titulo") or item.get("nome") or item.get("pergunta"),
                               "status": item.get("status"),
                               "pontos": round((len(common) + len(parcial) / 2) / max(len(query), 1), 3),
                               "termos": sorted(common | parcial)})
    return sorted(scored, key=lambda x: (-x["pontos"], x["id"]))[:n]


# ---------------------------------------------------------------- baseline

def _load_state(re_dir: Path) -> dict:
    path = re_dir / "state.json"
    return json.loads(path.read_text()) if path.exists() else {}


def criar_baseline(re_dir: Path, model: dict, nota: str) -> dict:
    """Congela requisitos e backlog. Recusa se o modelo estiver inconsistente ou houver conflito aberto."""
    errors = check(model)
    if errors:
        raise SystemExit("baseline recusada: modelo com problemas de integridade (rode `check`)")
    conflitos = [r["id"] for r in model["requisitos"] if r.get("status") == "conflito"]
    if conflitos:
        raise SystemExit(f"baseline recusada: requisitos em conflito: {', '.join(conflitos)}")
    folder = re_dir / "baselines"
    folder.mkdir(exist_ok=True)
    numbers = [int(m.group(1)) for f in folder.glob("B-*.json") if (m := regex.fullmatch(r"B-(\d+)\.json", f.name))]
    bid = f"B-{max(numbers, default=0) + 1:03d}"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snapshot = {"id": bid, "data": now, "nota": nota, "requisitos": model["requisitos"], "backlog": model["backlog"]}
    (folder / f"{bid}.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    state = _load_state(re_dir)
    state["baseline"] = bid
    state["atualizado_em"] = now
    (re_dir / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return {"baseline": bid, "requisitos": len(model["requisitos"]), "backlog": len(model["backlog"])}


def diff_baseline(re_dir: Path, model: dict, bid: str | None) -> dict:
    bid = bid or _load_state(re_dir).get("baseline")
    if not bid:
        raise SystemExit("nenhuma baseline: rode `baseline` antes")
    path = re_dir / "baselines" / f"{bid}.json"
    if not path.exists():
        raise SystemExit(f"{path} não existe")
    old = json.loads(path.read_text())
    report: dict = {"baseline": bid}
    for name in ("requisitos", "backlog"):
        before = {i["id"]: i for i in old.get(name, [])}
        after = {i["id"]: i for i in model[name]}
        report[name] = {
            "criados": sorted(set(after) - set(before)),
            "removidos": sorted(set(before) - set(after)),
            "alterados": sorted(i for i in before.keys() & after.keys() if before[i] != after[i]),
        }
    return report


# ---------------------------------------------------------------- exportação do backlog

JIRA_PRIORITY = {"Must": "Highest", "Should": "High", "Could": "Medium", "Won't": "Low"}
AZURE_PRIORITY = {"Must": "1", "Should": "2", "Could": "3", "Won't": "4"}
AZURE_STORY = {"agile": "User Story", "scrum": "Product Backlog Item", "basic": "Issue"}


def _labels(item: dict) -> list[str]:
    return list(item.get("labels") or []) + [f"req-{r}" for r in item.get("requisitos") or []] + [item["id"]]


def _body(item: dict, with_criteria: bool) -> str:
    parts = [item.get("descricao") or ""]
    if with_criteria and item.get("criterios_aceite"):
        parts.append("Critérios de aceite:\n" + "\n".join(f"- {c}" for c in item["criterios_aceite"]))
    if item.get("requisitos"):
        parts.append("Requisitos: " + ", ".join(item["requisitos"]))
    return "\n\n".join(p for p in parts if p)


def _ordered(model: dict) -> tuple[list[dict], list[dict]]:
    """Épicos e demais itens válidos; `pai` ausente em item que não é épico é erro de modelo."""
    items = [i for i in model["backlog"] if i.get("status") != "descartado"]
    known = {i["id"] for i in items}
    orphans = [i["id"] for i in items if not i["id"].startswith("EP-") and i.get("pai") not in known]
    if orphans:
        raise SystemExit(f"itens sem pai válido: {', '.join(orphans)}")
    return [i for i in items if i["id"].startswith("EP-")], items


def _children(items: list[dict], parent: str) -> list[dict]:
    return [i for i in items if i.get("pai") == parent]


def _keep(item: dict, delta: bool, items: list[dict]) -> bool:
    """No modo delta, fica o que está em `revisar` e os pais necessários para a hierarquia."""
    if not delta or item.get("status") == "revisar":
        return True
    return any(_keep(c, True, items) for c in _children(items, item["id"]))


def export_jira(model: dict, delta: bool = False) -> str:
    """Épico → história. Jira padrão não tem Feature: vira o label `feature-<ID>` nas histórias."""
    epics, items = _ordered(model)
    rows: list[tuple[str, str, str, str, str, str, list[str]]] = []
    next_id = 1

    def story_rows(parent_row: str, story: dict, extra: list[str]) -> None:
        nonlocal next_id
        if not _keep(story, delta, items):
            return
        rows.append((str(next_id), parent_row, "Story", story.get("titulo", ""), _body(story, True),
                     JIRA_PRIORITY.get(story.get("prioridade"), ""), _labels(story) + extra))
        next_id += 1

    for epic in epics:
        if not _keep(epic, delta, items):
            continue
        epic_row = str(next_id)
        rows.append((epic_row, "", "Epic", epic.get("titulo", ""), _body(epic, False),
                     JIRA_PRIORITY.get(epic.get("prioridade"), ""), _labels(epic)))
        next_id += 1
        for child in _children(items, epic["id"]):
            if child["id"].startswith("FT-"):
                for story in _children(items, child["id"]):
                    story_rows(epic_row, story, [f"feature-{child['id']}"])
            else:
                story_rows(epic_row, child, [])
    width = max((len(r[6]) for r in rows), default=1)
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writerow(["Issue Id", "Parent Id", "Issue Type", "Summary", "Description", "Priority"] + ["Labels"] * width)
    for r in rows:
        # Jira não aceita espaço em label.
        labels = [str(lb).replace(" ", "-") for lb in r[6]]
        writer.writerow(list(r[:6]) + labels + [""] * (width - len(labels)))
    return out.getvalue()


def export_azure(model: dict, processo: str = "agile", delta: bool = False) -> str:
    """Hierarquia por colunas Title N. Processo Basic não tem Feature: Epic → Issue, com tag da feature."""
    if processo not in AZURE_STORY:
        raise SystemExit(f"processo inválido: {processo} (agile, scrum, basic)")
    epics, items = _ordered(model)
    levels = 2 if processo == "basic" else 3
    out = io.StringIO()
    writer = csv.writer(out, quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writerow(["Work Item Type"] + [f"Title {n}" for n in range(1, levels + 1)]
                    + ["Description", "Acceptance Criteria", "Priority", "Tags"])

    def line(kind: str, level: int, item: dict, extra: list[str] | None = None) -> None:
        titles = [""] * levels
        titles[level] = item.get("titulo", "")
        writer.writerow([kind] + titles + [_body(item, False), "\n".join(item.get("criterios_aceite") or []),
                                           AZURE_PRIORITY.get(item.get("prioridade"), ""),
                                           "; ".join(_labels(item) + (extra or []))])

    story_type = AZURE_STORY[processo]
    for epic in epics:
        if not _keep(epic, delta, items):
            continue
        line("Epic", 0, epic)
        for child in _children(items, epic["id"]):
            if not _keep(child, delta, items):
                continue
            if not child["id"].startswith("FT-"):
                line(story_type, levels - 1, child)
            elif processo == "basic":
                for story in _children(items, child["id"]):
                    if _keep(story, delta, items):
                        line(story_type, 1, story, [f"feature-{child['id']}"])
            else:
                line("Feature", 1, child)
                for story in _children(items, child["id"]):
                    if _keep(story, delta, items):
                        line(story_type, 2, story)
    return out.getvalue()


# ---------------------------------------------------------------- pares amplos

NEGACAO = {"nao", "nunca", "jamais", "nenhum", "nenhuma", "sem", "proibido", "vedado", "impede"}


def pares_amplos(model: dict, n: int = 60) -> list[dict]:
    """Todos os pares do mesmo tema, ordenados pelo peso dos termos raros em comum.

    `pares` só levanta pares com sinal léxico (polaridade, números, exclusividade) e perde contradições
    de sentido. Esta lista não exige sinal: é para o agente (ou `rag-re-engine contradicoes`) ler e julgar.
    Pares já ligados por qualquer relação ficam de fora. `n` ≤ 0 devolve todos.
    """
    ativos = [r for r in model["requisitos"] if r.get("status") not in {"descartado", "obsoleto"}]
    sinais_lexicos = {(p["a"], p["b"]): p["motivo"] for p in pares_revisar(model, limite=10_000, por_regra_max=10_000)}
    ligados = set()
    for r in ativos:
        for alvos in (r.get("rel") or {}).values():
            for alvo in alvos:
                ligados |= {(r["id"], alvo), (alvo, r["id"])}
    bags, palavras = {}, {}
    for r in ativos:
        plain = _plain(f"{r.get('titulo', '')} {r.get('enunciado', '')}")
        palavras[r["id"]] = set(regex.findall(r"[a-z0-9]+", plain))
        bags[r["id"]] = {w[:5] for w in _tokens(plain) - NEGLIGENCIAVEIS if len(w) >= 4}
    freq: dict[str, int] = {}
    for radicais in bags.values():
        for w in radicais:
            freq[w] = freq.get(w, 0) + 1
    pares = []
    for i, a in enumerate(ativos):
        for b in ativos[i + 1:]:
            if (a["id"], b["id"]) in ligados:
                continue
            comuns = bags[a["id"]] & bags[b["id"]]
            if not comuns:
                continue
            sinais = []
            motivo = sinais_lexicos.get((a["id"], b["id"])) or sinais_lexicos.get((b["id"], a["id"]))
            if motivo:
                sinais.append(motivo)
            if bool(palavras[a["id"]] & NEGACAO) != bool(palavras[b["id"]] & NEGACAO):
                sinais.append("negação de um lado só")
            peso = sum(1 / freq[w] for w in comuns) * (1.5 if sinais else 1)
            pares.append({"a": a["id"], "b": b["id"], "pontos": round(peso, 3), "termos": sorted(comuns), "sinais": sinais,
                          "enunciado_a": a.get("enunciado", ""), "enunciado_b": b.get("enunciado", "")})
    pares.sort(key=lambda p: (-p["pontos"], p["a"], p["b"]))
    return pares[:n] if n > 0 else pares


# ---------------------------------------------------------------- vigiar

def _citam(model: dict, fonte: dict) -> list[str]:
    """IDs do modelo que citam a fonte, por `fontes_id` ou pelo arquivo na citação."""
    caminho = str(fonte.get("path", ""))
    nome = Path(caminho).name
    out = []
    for name in COLLECTIONS:
        for item in model[name]:
            if fonte.get("id") in (item.get("fontes_id") or []):
                out.append(item["id"])
                continue
            for cit in item.get("fontes") or []:
                arq = _citation_file(cit)
                if arq and (caminho.endswith(arq) or Path(arq).name == nome):
                    out.append(item["id"])
                    break
    return out


def vigiar(re_dir: Path) -> dict:
    """Gatilho automático de manutenção: o que mudou nas fontes e quais itens citam o que mudou. Não grava nada."""
    mudou = scan_fontes(re_dir, update=False)
    model = load(re_dir)
    por_path = {f["path"]: f for f in model["fontes"].get("fontes", [])}
    afetados = {}
    for p in mudou["alteradas"] + mudou["removidas"]:
        ids = _citam(model, por_path.get(p, {"path": p}))
        if ids:
            afetados[p] = ids
    total = len(mudou["novas"]) + len(mudou["alteradas"]) + len(mudou["removidas"])
    return {"mudancas": total, "novas": mudou["novas"], "alteradas": mudou["alteradas"], "removidas": mudou["removidas"],
            "itens_afetados": afetados}


def mensagem_vigiar(rel: dict) -> str:
    """Texto curto para o agente, usado pelo hook de início de sessão."""
    if not rel["mudancas"]:
        return ""
    linhas = [f"[re-copilot] {rel['mudancas']} fonte(s) mudaram desde o último registro em .re/fontes.json."]
    for rotulo in ("novas", "alteradas", "removidas"):
        if rel[rotulo]:
            amostra = ", ".join(rel[rotulo][:8]) + (" …" if len(rel[rotulo]) > 8 else "")
            linhas.append(f"- {rotulo}: {amostra}")
    for p, ids in rel["itens_afetados"].items():
        linhas.append(f"- {p} é citada por: {', '.join(ids[:12])}")
    linhas.append("Siga a manutenção da skill re-copilot (gatilho `fonte`): leia o que mudou, classifique cada informação, "
                  "rode `impacto` nos itens afetados e só depois `recop.py fontes --update`.")
    return "\n".join(linhas)


# ---------------------------------------------------------------- extrair (docx, xlsx, pptx, csv)

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _xml(zf, name: str):
    import xml.etree.ElementTree as ET
    return ET.fromstring(zf.read(name))


def texto_docx(path: Path) -> str:
    """Parágrafos (títulos viram `#`) e tabelas em Markdown, na ordem do documento."""
    import zipfile
    with zipfile.ZipFile(path) as zf:
        body = _xml(zf, "word/document.xml").find(f"{W}body")
    out = []

    def texto(el) -> str:
        return "".join(t.text or "" for t in el.iter(f"{W}t")).strip()

    for el in list(body) if body is not None else []:
        if el.tag == f"{W}p":
            t = texto(el)
            if not t:
                continue
            estilo = el.find(f"{W}pPr/{W}pStyle")
            nome = (estilo.get(f"{W}val") if estilo is not None else "") or ""
            nivel = regex.search(r"(?:heading|titulo|título|ttulo)\s*(\d)", nome, regex.I)
            out.append(f"{'#' * min(int(nivel.group(1)) + 1, 6)} {t}" if nivel else ("# " + t if nome.lower() == "title" else t))
        elif el.tag == f"{W}tbl":
            linhas = [[texto(c).replace("|", "\\|") for c in tr.iter(f"{W}tc")] for tr in el.iter(f"{W}tr")]
            if linhas:
                out.append("| " + " | ".join(linhas[0]) + " |\n|" + "---|" * len(linhas[0]))
                out += ["| " + " | ".join(lin) + " |" for lin in linhas[1:]]
    return "\n\n".join(out)


def texto_pptx(path: Path) -> str:
    import zipfile
    with zipfile.ZipFile(path) as zf:
        slides = sorted((n for n in zf.namelist() if regex.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(regex.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
        out = []
        for i, nome in enumerate(slides, 1):
            paragrafos = ["".join(t.text or "" for t in p.iter(f"{A}t")).strip() for p in _xml(zf, nome).iter(f"{A}p")]
            out.append(f"## Slide {i}\n\n" + "\n".join(p for p in paragrafos if p))
    return "\n\n".join(out)


def _col(ref: str) -> int:
    n = 0
    for ch in regex.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def linhas_xlsx(path: Path) -> dict[str, list[list[str]]]:
    """Planilhas como listas de linhas (valores em texto). Uso interno: só agregados saem daqui."""
    import zipfile
    with zipfile.ZipFile(path) as zf:
        nomes = zf.namelist()
        compartilhadas = []
        if "xl/sharedStrings.xml" in nomes:
            compartilhadas = ["".join(t.text or "" for t in si.iter(f"{S}t")) for si in _xml(zf, "xl/sharedStrings.xml").iter(f"{S}si")]
        rels = {r.get("Id"): r.get("Target") for r in _xml(zf, "xl/_rels/workbook.xml.rels")}
        planilhas = {}
        for sh in _xml(zf, "xl/workbook.xml").iter(f"{S}sheet"):
            alvo = rels.get(sh.get(f"{R_NS}id"), "")
            alvo = alvo.lstrip("/") if alvo.startswith("/") else "xl/" + alvo
            if alvo not in nomes:
                continue
            linhas = []
            for row in _xml(zf, alvo).iter(f"{S}row"):
                valores: dict[int, str] = {}
                for c in row.iter(f"{S}c"):
                    v = c.find(f"{S}v")
                    if c.get("t") == "s" and v is not None:
                        val = compartilhadas[int(v.text)]
                    elif c.get("t") == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(f"{S}t"))
                    else:
                        val = v.text if v is not None else ""
                    valores[_col(c.get("r", "A1"))] = val or ""
                if valores:
                    linhas.append([valores.get(i, "") for i in range(max(valores) + 1)])
            planilhas[sh.get("name")] = linhas
    return planilhas


def _tipo_valor(v: str) -> str:
    v = v.strip()
    if not v:
        return "vazio"
    if regex.fullmatch(r"-?\d+(?:[.,]\d+)?", v):
        return "número"
    if regex.fullmatch(r"\d{1,4}[-/]\d{1,2}[-/]\d{1,4}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?", v):
        return "data"
    return "texto"


def agregados_tabela(nome: str, linhas: list[list[str]]) -> str:
    """Cabeçalho, contagem e perfil de cada coluna. Nunca devolve registros; categorias só em colunas de baixa cardinalidade."""
    if not linhas:
        return f"## {nome}\n\n(vazia)"
    cab, dados = linhas[0], linhas[1:]
    out = [f"## {nome}", "", f"{len(dados)} linha(s) de dados, {len(cab)} coluna(s).", "",
           "| coluna | tipo | preenchida | distintos | observação |", "|---|---|---|---|---|"]
    for i, col in enumerate(cab):
        valores = [lin[i].strip() if i < len(lin) else "" for lin in dados]
        cheios = [v for v in valores if v]
        tipos = {}
        for v in cheios:
            t = _tipo_valor(v)
            tipos[t] = tipos.get(t, 0) + 1
        tipo = max(tipos, key=tipos.get) if tipos else "vazio"
        distintos = len(set(cheios))
        obs = ""
        if tipo == "número" and cheios:
            nums = [float(v.replace(",", ".")) for v in cheios if _tipo_valor(v) == "número"]
            obs = f"mín {min(nums):g}, máx {max(nums):g}"
        elif tipo == "texto" and 0 < distintos <= 8 and len(cheios) >= 10 and distintos / len(cheios) <= 0.3:
            obs = "categorias: " + ", ".join(sorted(set(cheios)))
        pct = f"{100 * len(cheios) // max(len(valores), 1)}%"
        out.append("| " + " | ".join(_cell(x) for x in (col or f"(coluna {i + 1})", tipo, pct, distintos, mascarar(obs))) + " |")
    return "\n".join(out)


def extrair(path: Path, re_dir: Path, sistema: str = "geral") -> Path:
    """Transcreve docx, pptx, xlsx e csv para `.re/extraidos/<sistema>-<nome>.md` (indexável), sem copiar registros."""
    if SENSITIVE_FILES.search(str(path)):
        raise SystemExit(f"recusado: {path.name} é arquivo de credenciais")
    suffix = path.suffix.lower()
    if suffix == ".docx":
        corpo = mascarar(texto_docx(path))
    elif suffix == ".pptx":
        corpo = mascarar(texto_pptx(path))
    elif suffix in {".xlsx", ".xlsm"}:
        corpo = "\n\n".join(agregados_tabela(nome, linhas) for nome, linhas in linhas_xlsx(path).items())
    elif suffix == ".csv":
        texto = path.read_text(errors="replace")
        dialeto = csv.Sniffer().sniff(texto[:4096], delimiters=",;\t|") if texto.strip() else csv.excel
        corpo = agregados_tabela(path.name, list(csv.reader(io.StringIO(texto), dialeto)))
    else:
        raise SystemExit(f"formato não suportado por `extrair`: {suffix} (use docx, pptx, xlsx ou csv)")
    destino = re_dir / "extraidos" / f"{sistema}-{path.stem}.md"
    destino.parent.mkdir(parents=True, exist_ok=True)
    try:
        origem = path.resolve().relative_to(re_dir.resolve().parent)
    except ValueError:
        origem = path.name
    destino.write_text(f"Transcrição de `{origem}` (gerada por recop.py extrair; só estrutura e agregados).\n\n{corpo}\n")
    return destino


# ---------------------------------------------------------------- esquema de banco ao vivo (só leitura)

def _sem_senha(dsn: str) -> str:
    return regex.sub(r"(//[^:/@]+):[^@]*@", r"\1:***@", dsn)


# Ruído de sessão dos dumps. Cada padrão casa a linha inteira e só comandos que o próprio dump gera: um `SET` solto pode ser
# a cláusula de um UPDATE dentro de uma função, e apagá-lo mudaria a regra de negócio.
RUIDO_DUMP = regex.compile(
    r"SET (?:statement_timeout|lock_timeout|idle_in_transaction_session_timeout|transaction_timeout|client_encoding|"
    r"standard_conforming_strings|check_function_bodies|xmloption|client_min_messages|row_security|default_tablespace|"
    r"default_table_access_method) = [^;]*;"
    r"|SELECT pg_catalog\.set_config\('search_path', '', false\);"
    r"|\\(?:un)?restrict \S+"
    r"|-- Dumped (?:from|by) .*"
    r"|/\*M?!\d+ SET .*\*/ ?;+|/\*M!\d+\\- enable the sandbox mode \*/ ?"
    r"|/\*!\d+ DROP \w+ IF EXISTS `[^`]*` ?\*/ ?;+"
    r"|SET @saved_cs_client += @@character_set_client;|SET character_set_client = (?:@saved_cs_client|\w+);"
)


def _limpar_dump(dump: str) -> str:
    """Tira o ruído de sessão e o que muda a cada execução (token `\\restrict`, contador AUTO_INCREMENT)."""
    linhas = [l for l in dump.splitlines() if not RUIDO_DUMP.fullmatch(l.rstrip())]
    texto = "\n".join(linhas)
    texto = regex.sub(r"(?m)^(\) ENGINE=\w+) AUTO_INCREMENT=\d+", r"\1", texto)
    # Tabela provisória que o mysqldump cria antes da view de verdade.
    texto = regex.sub(r"(?m)^/\*!50001 CREATE VIEW `[^`]*` AS SELECT ?\n(?: (?:1|NULL) AS `[^`]*`,?\s*)+\*/;\n?", "", texto)
    return regex.sub(r"\n{3,}", "\n\n", texto).strip("\n") + "\n"


def esquema_banco(dsn: str, runner=None) -> str:
    """Estrutura (DDL) de um banco ao vivo, sem dados, em conexão de leitura.

    sqlite:///caminho.db (biblioteca padrão, modo somente leitura), postgresql://… (pg_dump --schema-only)
    e mysql://… (mysqldump --no-data). Senha por variável de ambiente (PGPASSWORD, MYSQL_PWD), nunca no DSN.
    """
    import shutil
    import subprocess
    from urllib.parse import unquote, urlparse
    exige = runner is None
    runner = runner or (lambda cmd, env: subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300))
    url = urlparse(dsn)
    if url.password:
        raise SystemExit("não coloque a senha no DSN: use PGPASSWORD ou MYSQL_PWD")
    if url.scheme == "sqlite":
        import sqlite3
        resto = dsn.split(":", 1)[1]
        # Convenção do SQLAlchemy: sqlite:///relativo.db e sqlite:////absoluto.db.
        caminho = unquote(resto[3:] if resto.startswith("///") else resto[2:] if resto.startswith("//") else resto)
        con = sqlite3.connect(f"file:{caminho}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                               "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, name").fetchall()
        finally:
            con.close()
        ddl = ";\n\n".join(r[0] for r in rows) + (";\n" if rows else "")
    elif url.scheme in {"postgres", "postgresql"}:
        if exige and not shutil.which("pg_dump"):
            raise SystemExit("pg_dump não encontrado: instale o cliente do PostgreSQL")
        proc = runner(["pg_dump", "--schema-only", "--no-owner", "--no-privileges", "--dbname", dsn], dict(os.environ))
        if proc.returncode:
            raise SystemExit(f"pg_dump falhou: {proc.stderr.strip()[:400]}")
        ddl = _limpar_dump(proc.stdout)
    elif url.scheme in {"mysql", "mariadb"}:
        # O cliente do MariaDB 11+ só traz `mariadb-dump`.
        exe = next((e for e in ("mysqldump", "mariadb-dump") if shutil.which(e)), None)
        if exige and not exe:
            raise SystemExit("mysqldump não encontrado: instale o cliente do MySQL/MariaDB")
        cmd = [exe or "mysqldump", "--no-data", "--skip-comments", "--single-transaction", "--no-tablespaces",
               "--skip-add-drop-table", "--routines", "--triggers", "--events",
               "-h", url.hostname or "localhost", "-P", str(url.port or 3306)]
        if url.username:
            cmd += ["-u", unquote(url.username)]
        proc = runner(cmd + [url.path.lstrip("/")], dict(os.environ))
        if proc.returncode:
            dica = ("\nO usuário de leitura precisa de SELECT, SHOW VIEW, TRIGGER e EVENT no banco e, para ler rotinas, "
                    "SHOW_ROUTINE (MySQL 8) ou SELECT em mysql.proc (MariaDB)."
                    if regex.search(r"denied|privilege", proc.stderr, regex.I) else "")
            raise SystemExit(f"mysqldump falhou: {proc.stderr.strip()[:400]}{dica}")
        ddl = _limpar_dump(proc.stdout)
    else:
        raise SystemExit(f"esquema não suportado: {url.scheme} (sqlite, postgresql, mysql)")
    return f"-- estrutura de {_sem_senha(dsn)} (recop.py esquema; sem dados)\n" + mascarar(ddl)


# ---------------------------------------------------------------- publicar (Jira / Azure DevOps via API)

def _plano_publicacao(model: dict, destino: str, processo: str, publicado: dict, delta: bool) -> list[dict]:
    epics, items = _ordered(model)
    por_id = {i["id"]: i for i in items}
    feito = publicado.get(destino, {})
    plano = []

    def tipo(item: dict) -> str:
        if item["id"].startswith("EP-"):
            return "Epic"
        if item["id"].startswith("FT-"):
            return "Feature"
        return "Story" if destino == "jira" else AZURE_STORY[processo]

    def pai(item: dict) -> str | None:
        p = item.get("pai")
        if destino == "jira" or processo == "basic":
            # Sem nível Feature: a história pendura no épico da feature.
            while p and p.startswith("FT-"):
                p = por_id[p].get("pai")
        return p

    def visitar(item: dict) -> None:
        sem_feature = item["id"].startswith("FT-") and (destino == "jira" or processo == "basic")
        if not sem_feature and (not delta or item["id"] not in feito or item.get("status") == "revisar"):
            extra = [f"feature-{item['pai']}"] if (str(item.get("pai", "")).startswith("FT-") and
                                                    (destino == "jira" or processo == "basic")) else []
            plano.append({"id": item["id"], "acao": "atualizar" if item["id"] in feito else "criar", "tipo": tipo(item),
                          "titulo": item.get("titulo", ""), "pai": pai(item), "chave": feito.get(item["id"]),
                          "labels": _labels(item) + extra})
        for filho in _children(items, item["id"]):
            visitar(filho)

    for epic in epics:
        visitar(epic)
    return plano


def _http(opener, metodo: str, url: str, corpo, cabecalhos: dict) -> dict:
    from urllib.error import HTTPError
    from urllib.request import Request
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = Request(url, data=dados, method=metodo, headers=cabecalhos)
    try:
        with opener(req) as resp:
            texto = resp.read().decode() or "{}"
    except HTTPError as exc:
        detalhe = exc.read().decode(errors="replace")[:400]
        raise SystemExit(f"{metodo} {url} → HTTP {exc.code}: {detalhe}") from None
    return json.loads(texto)


def _env(*nomes: str) -> dict:
    faltam = [n for n in nomes if not os.environ.get(n)]
    if faltam:
        raise SystemExit("defina as variáveis de ambiente: " + ", ".join(faltam))
    return {n: os.environ[n] for n in nomes}


def publicar(re_dir: Path, model: dict, destino: str, aplicar: bool = False, processo: str = "agile",
             delta: bool = False, opener=None) -> dict:
    """Cria ou atualiza o backlog no Jira ou no Azure DevOps. Sem `aplicar`, só mostra o plano (nada sai da máquina).

    Idempotente: `.re/publicado.json` guarda ID do modelo → chave remota; repetir atualiza em vez de duplicar.
    Jira: JIRA_URL, JIRA_EMAIL, JIRA_TOKEN, JIRA_PROJETO (tipos: JIRA_TIPO_EPICO, JIRA_TIPO_HISTORIA).
    Azure DevOps: AZURE_DEVOPS_ORG (https://dev.azure.com/<org>), AZURE_DEVOPS_PROJETO, AZURE_DEVOPS_PAT.
    """
    import base64
    from urllib.parse import quote
    from urllib.request import urlopen
    if destino not in {"jira", "azure"}:
        raise SystemExit("destino: jira ou azure")
    if destino == "azure" and processo not in AZURE_STORY:
        raise SystemExit(f"processo inválido: {processo} (agile, scrum, basic)")
    arquivo = re_dir / "publicado.json"
    publicado = json.loads(arquivo.read_text()) if arquivo.exists() else {}
    plano = _plano_publicacao(model, destino, processo, publicado, delta)
    if not aplicar:
        return {"destino": destino, "aplicado": False, "plano": plano}
    opener = opener or (lambda req: urlopen(req, timeout=60))
    por_id = {i["id"]: i for i in model["backlog"]}
    mapa = publicado.setdefault(destino, {})
    feitos = []
    if destino == "jira":
        env = _env("JIRA_URL", "JIRA_EMAIL", "JIRA_TOKEN", "JIRA_PROJETO")
        base = env["JIRA_URL"].rstrip("/")
        auth = base64.b64encode(f"{env['JIRA_EMAIL']}:{env['JIRA_TOKEN']}".encode()).decode()
        cab = {"Authorization": f"Basic {auth}", "Content-Type": "application/json", "Accept": "application/json"}
        tipos = {"Epic": os.environ.get("JIRA_TIPO_EPICO", "Epic"), "Story": os.environ.get("JIRA_TIPO_HISTORIA", "Story")}
        for passo in plano:
            item = por_id[passo["id"]]
            campos = {"summary": passo["titulo"], "description": _body(item, passo["tipo"] != "Epic"),
                      "labels": [str(lb).replace(" ", "-") for lb in passo["labels"]]}
            if passo["acao"] == "atualizar":
                _http(opener, "PUT", f"{base}/rest/api/2/issue/{quote(passo['chave'])}", {"fields": campos}, cab)
            else:
                campos |= {"project": {"key": env["JIRA_PROJETO"]}, "issuetype": {"name": tipos[passo["tipo"]]}}
                if passo["pai"] and passo["pai"] in mapa:
                    campos["parent"] = {"key": mapa[passo["pai"]]}
                mapa[passo["id"]] = _http(opener, "POST", f"{base}/rest/api/2/issue", {"fields": campos}, cab)["key"]
            feitos.append({**passo, "chave": mapa[passo["id"]]})
            arquivo.write_text(json.dumps(publicado, ensure_ascii=False, indent=2) + "\n")
    else:
        env = _env("AZURE_DEVOPS_ORG", "AZURE_DEVOPS_PROJETO", "AZURE_DEVOPS_PAT")
        base = f"{env['AZURE_DEVOPS_ORG'].rstrip('/')}/{quote(env['AZURE_DEVOPS_PROJETO'])}/_apis/wit/workitems"
        auth = base64.b64encode(f":{env['AZURE_DEVOPS_PAT']}".encode()).decode()
        cab = {"Authorization": f"Basic {auth}", "Content-Type": "application/json-patch+json"}
        from html import escape
        for passo in plano:
            item = por_id[passo["id"]]
            ops = [{"op": "add", "path": "/fields/System.Title", "value": passo["titulo"]},
                   {"op": "add", "path": "/fields/System.Description",
                    "value": escape(_body(item, False)).replace("\n", "<br>")},
                   {"op": "add", "path": "/fields/System.Tags", "value": "; ".join(map(str, passo["labels"]))}]
            if item.get("criterios_aceite"):
                ops.append({"op": "add", "path": "/fields/Microsoft.VSTS.Common.AcceptanceCriteria",
                            "value": "<br>".join(escape(c) for c in item["criterios_aceite"])})
            if AZURE_PRIORITY.get(item.get("prioridade")):
                ops.append({"op": "add", "path": "/fields/Microsoft.VSTS.Common.Priority",
                            "value": int(AZURE_PRIORITY[item["prioridade"]])})
            if passo["acao"] == "atualizar":
                _http(opener, "PATCH", f"{base}/{passo['chave']}?api-version=7.1", ops, cab)
            else:
                if passo["pai"] and passo["pai"] in mapa:
                    ops.append({"op": "add", "path": "/relations/-",
                                "value": {"rel": "System.LinkTypes.Hierarchy-Reverse", "url": f"{base}/{mapa[passo['pai']]}"}})
                criado = _http(opener, "POST", f"{base}/${quote(passo['tipo'])}?api-version=7.1", ops, cab)
                mapa[passo["id"]] = str(criado["id"])
            feitos.append({**passo, "chave": mapa[passo["id"]]})
            arquivo.write_text(json.dumps(publicado, ensure_ascii=False, indent=2) + "\n")
    return {"destino": destino, "aplicado": True, "feitos": feitos}


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="recop.py", description=__doc__.splitlines()[0])
    parser.add_argument("--re", type=Path, default=Path(".re"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("render")
    ini = sub.add_parser("init")
    ini.add_argument("projeto")
    sub.add_parser("lint")
    pa = sub.add_parser("pares")
    pa.add_argument("--amplo", action="store_true", help="todos os pares do mesmo tema, sem exigir sinal léxico")
    pa.add_argument("-n", type=int, default=60)
    vg = sub.add_parser("vigiar")
    vg.add_argument("--hook", action="store_true", help="texto para hook de início de sessão; silencioso sem mudança")
    vg.add_argument("--intervalo", type=int, help="repete a cada N segundos, avisando só quando algo novo mudar")
    ex = sub.add_parser("extrair")
    ex.add_argument("arquivo", type=Path)
    ex.add_argument("--sistema", default="geral")
    es = sub.add_parser("esquema")
    es.add_argument("dsn")
    es.add_argument("--sistema", default="geral")
    es.add_argument("--saida", type=Path, help="default: .re/extraidos/<sistema>-esquema.sql")
    pu = sub.add_parser("publicar")
    pu.add_argument("destino", choices=["jira", "azure"])
    pu.add_argument("--processo", default="agile")
    pu.add_argument("--aplicar", action="store_true", help="envia de fato; sem isso, só mostra o plano")
    pu.add_argument("--delta", action="store_true", help="só itens novos ou em `revisar`")
    sub.add_parser("ligacoes")
    ve = sub.add_parser("ver")
    ve.add_argument("arquivo", type=Path)
    ve.add_argument("--linhas")
    vf = sub.add_parser("verificar")
    vf.add_argument("--docs", type=Path, help="pasta de entregáveis a conferir")
    sub.add_parser("status")
    f = sub.add_parser("fontes")
    f.add_argument("--update", action="store_true")
    i = sub.add_parser("impacto")
    i.add_argument("id", nargs="+")
    i.add_argument("--depth", type=int, default=3)
    c = sub.add_parser("candidatos")
    c.add_argument("texto")
    c.add_argument("-n", type=int, default=8)
    b = sub.add_parser("baseline")
    b.add_argument("--nota", default="")
    d = sub.add_parser("diff")
    d.add_argument("baseline", nargs="?")
    e = sub.add_parser("exportar")
    e.add_argument("destino", choices=["jira", "azure"])
    e.add_argument("--processo", default="agile")
    e.add_argument("--delta", action="store_true", help="só itens em `revisar` e seus pais")
    e.add_argument("--saida", type=Path)
    args = parser.parse_args(argv)

    if args.cmd == "init":
        for path in init_projeto(args.re, args.projeto):
            print(f"criado {path}")
        return 0
    if args.cmd == "ver":
        print(ver_arquivo(args.arquivo, args.linhas))
        return 0
    if args.cmd == "vigiar" and args.hook and not args.re.is_dir():
        return 0  # hook em projeto sem .re: silêncio
    if not args.re.is_dir():
        print(f"{args.re} não existe", file=sys.stderr)
        return 2
    if args.cmd == "vigiar":
        if args.hook:
            print(mensagem_vigiar(vigiar(args.re)))
            return 0
        if not args.intervalo:
            print(json.dumps(vigiar(args.re), ensure_ascii=False, indent=2))
            return 0
        import time
        visto = None
        while True:
            rel = vigiar(args.re)
            assinatura = json.dumps(rel, sort_keys=True)
            if rel["mudancas"] and assinatura != visto:
                print(mensagem_vigiar(rel), flush=True)
            visto = assinatura
            time.sleep(args.intervalo)
    if args.cmd == "extrair":
        print(f"gerado {extrair(args.arquivo, args.re, args.sistema)}")
        return 0
    if args.cmd == "esquema":
        saida = args.saida or args.re / "extraidos" / f"{args.sistema}-esquema.sql"
        saida.parent.mkdir(parents=True, exist_ok=True)
        saida.write_text(esquema_banco(args.dsn))
        print(f"gerado {saida}")
        return 0
    if args.cmd == "fontes":
        print(json.dumps(scan_fontes(args.re, args.update), ensure_ascii=False, indent=2))
        return 0
    model = load(args.re)
    if args.cmd == "check":
        errors = check(model)
        print("\n".join(errors) if errors else "ok")
        return 1 if errors else 0
    if args.cmd == "render":
        errors = check(model)
        for path in render(args.re, model):
            print(f"gerado {path}")
        if errors:
            print(f"atenção: {len(errors)} problema(s) de integridade — rode `check`", file=sys.stderr)
        return 0
    if args.cmd == "verificar":
        report = verificar(args.re, model, args.docs)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if any(report.values()) else 0
    if args.cmd == "pares":
        print(json.dumps(pares_amplos(model, args.n) if args.amplo else pares_revisar(model), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "ligacoes":
        print(json.dumps(ligacoes(args.re, model), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "lint":
        report = lint(model, args.re)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if any(report.values()) else 0
    if args.cmd == "status":
        print(json.dumps(status(args.re, model), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "impacto":
        print(json.dumps(impacto_multi(model, args.id, args.depth), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "candidatos":
        print(json.dumps(candidatos(model, args.texto, args.n), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "baseline":
        print(json.dumps(criar_baseline(args.re, model, args.nota), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "diff":
        print(json.dumps(diff_baseline(args.re, model, args.baseline), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "publicar":
        print(json.dumps(publicar(args.re, model, args.destino, args.aplicar, args.processo, args.delta),
                         ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "exportar":
        text = export_jira(model, args.delta) if args.destino == "jira" else export_azure(model, args.processo, args.delta)
        if args.saida:
            args.saida.parent.mkdir(parents=True, exist_ok=True)
            args.saida.write_text(text)
            print(f"gerado {args.saida}")
        else:
            print(text, end="")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
