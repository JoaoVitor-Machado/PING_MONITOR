"""
Monitor de Filiais v3.0 (06/11/2026)

Monitora as filiais por ping. Cada filial tem varios dispositivos (roteador
principal, impressora, PC, camera...). A cada 30 segundos manda 5 pings para
cada dispositivo e guarda latencia, perda de pacotes e jitter em SQLite.
O painel (http://<servidor>:8765) mostra visao geral, pagina da filial com
graficos por dispositivo (de 1 hora a 30 dias, com zoom), calendario de
disponibilidade e relatorio mensal, e toca um ALARME SONORO no navegador
quando um dispositivo marcado fica sem responder.

A disponibilidade da filial (calendario, relatorio, meta) e a do roteador
principal. So usa a biblioteca padrao do Python (3.10+). Windows.

v3.0 (06/11/2026): filial com varios dispositivos (tipo, principal, alarme);
     cadastro em lote; alarme sonoro no painel no lugar do e-mail (e-mail e
     resumo diario removidos); ping a cada 30 s; detalhe dos pings guardado
     30 dias; graficos de 1 h a 30 dias com intervalo livre e zoom; tema
     escuro; relatorio mais simples.
v2.0 (05/11/2026): filiais, perda/jitter, calendario, relatorio, senha.
v1.0 (05/11/2026): primeira versao.

Uso:
    pythonw monitor_ping.py                 (segundo plano, abre o navegador)
    python  monitor_ping.py --sem-navegador (com console, para ver o log)
"""
VERSAO = "3.17"

import argparse
import base64
import calendar
import configparser
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import re
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("monitor")
PASTA_PROGRAMA = Path(__file__).resolve().parent

CONFIG_PADRAO = """\
[monitor]
# segundos entre uma rodada de ping e a proxima
intervalo = 30
# pings enviados por rodada para cada dispositivo (mede perda e jitter)
pings_por_rodada = 5
# rodadas seguidas sem nenhuma resposta para considerar o dispositivo FORA (e tocar o alarme)
falhas_para_alerta = 3
# tempo maximo de espera de cada ping, em milissegundos
timeout_ms = 1000
# meta de disponibilidade em % (colore o calendario e o relatorio)
meta_disponibilidade = 97
# dias de detalhe de cada ping (graficos); o resumo por dia (calendario/relatorio) fica para sempre
dias_historico = 30

[web]
# 127.0.0.1 = so esta maquina abre o painel; 0.0.0.0 = qualquer maquina da rede (servidor)
endereco = 127.0.0.1
porta = 8765
# usuario e senha do painel; em branco = sem senha
usuario =
senha =

[inventario]
# porta HTTPS onde o agente de inventario dos PCs manda os dados (0 = desligado)
porta_agente = 8766
# nome ou IP que os PCs usam para chegar neste servidor (vai dentro do instalador do agente).
# em branco = o nome usado para abrir o painel (ex. fileserver). Filial que nao resolve o nome: use o IP.
endereco_agentes =
# minutos entre um ping e outro nos PCs cadastrados pelo agente (so registro: sem alarme)
intervalo_pcs_min = 5
# --- monitoramento dos PCs (agente 1.1 ou mais novo): disco, memoria, processos e programas
# minutos entre um envio e outro de disco/memoria/processos (o agente aprende o valor no envio seguinte)
intervalo_metricas_min = 15
# ocupacao do disco em %: acima de disco_atencao_pct = atencao (amarelo); acima de disco_critico_pct = critico
disco_atencao_pct = 80
disco_critico_pct = 90
# uso da memoria RAM em % (media da ultima hora) acima do qual o PC fica em atencao
ram_atencao_pct = 90
# processo com consumo excessivo: acima de X GB ou acima de Y% da memoria do PC
processo_excessivo_gb = 2
processo_excessivo_pct = 30
# atualizacao automatica dos agentes (1.2 ou mais novo): sim = quando a versao do agente.ps1 da pasta "agente"
# deste monitor for diferente da instalada no PC, o agente baixa, confere e troca sozinho; nao = so pelo .bat
atualizar_agentes = sim
"""

RE_TEMPO = re.compile(r"(?:tempo|time)\s*[=<]\s*(\d+)\s*ms", re.I)
RE_ENDERECO = re.compile(r"^[A-Za-z0-9:][A-Za-z0-9.\-:%]{0,252}$")  # nunca comecar com '-' (viraria opcao do ping)
CREATE_NO_WINDOW = 0x08000000
FMT = "%Y-%m-%d %H:%M:%S"
CAMPOS_FILIAL = ("nome", "operadora", "circuito", "velocidade", "contato", "obs")
TIPO_PRINCIPAL = "Roteador principal"
# v3.12: lista padrao de tipos (tabela tipos_dispositivo). PC (agente) e Roteador principal nao podem sair.
TIPOS_PADRAO = ("Roteador principal", "Link backup", "Firewall", "Switch", "Servidor", "PC", "Impressora",
                "Camera / DVR", "Access point (Wi-Fi)", "Telefone IP", "Relogio de ponto", "Outro")
TIPOS_TRAVADOS = ("roteador principal", "pc")
BALDES = (30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200)


def agora():
    return datetime.now().strftime(FMT)


def fmt_duracao(seg):
    if not seg:
        return ""
    seg = int(seg)
    d, seg = divmod(seg, 86400)
    h, seg = divmod(seg, 3600)
    m, s = divmod(seg, 60)
    if d:
        return f"{d}d {h}h{m:02d}m"
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def num_br(v, casas=1):
    if v is None:
        return ""
    return f"{v:.{casas}f}".replace(".", ",")


def disp(rodadas, ok):
    return round(100.0 * (ok or 0) / rodadas, 2) if rodadas else None


# ---------------------------------------------------------------- config
class Config:
    def __init__(self, arq: Path):
        if not arq.exists():
            arq.write_text(CONFIG_PADRAO, encoding="utf-8")
        cp = configparser.ConfigParser(interpolation=None)
        cp.read_string(CONFIG_PADRAO)  # padroes; o arquivo sobrescreve
        cp.read(arq, encoding="utf-8")
        m, w = cp["monitor"], cp["web"]
        self.intervalo = max(10, m.getint("intervalo"))
        self.pings_por_rodada = min(10, max(1, m.getint("pings_por_rodada")))
        self.falhas_para_alerta = max(1, m.getint("falhas_para_alerta"))
        self.timeout_ms = max(100, m.getint("timeout_ms"))
        self.meta = float(m.get("meta_disponibilidade").replace(",", "."))
        self.dias_historico = max(1, m.getint("dias_historico"))
        self.web_endereco = w.get("endereco").strip()
        self.web_porta = w.getint("porta")
        self.web_usuario = w.get("usuario").strip()
        self.web_senha = w.get("senha")
        i = cp["inventario"]
        self.porta_agente = i.getint("porta_agente")
        self.endereco_agentes = i.get("endereco_agentes").strip()
        self.intervalo_pcs = max(self.intervalo, int(float(i.get("intervalo_pcs_min").replace(",", ".")) * 60))

        def fl(k):
            return float(i.get(k).replace(",", "."))
        self.intervalo_metricas_min = int(min(1440, max(5, fl("intervalo_metricas_min"))))
        self.disco_atencao = min(99.0, max(1.0, fl("disco_atencao_pct")))
        self.disco_critico = min(99.9, max(self.disco_atencao, fl("disco_critico_pct")))
        self.ram_atencao = min(100.0, max(1.0, fl("ram_atencao_pct")))
        self.proc_gb = max(0.1, fl("processo_excessivo_gb"))
        self.proc_pct = min(100.0, max(1.0, fl("processo_excessivo_pct")))
        self.atualizar_agentes = i.get("atualizar_agentes").strip().lower() in ("sim", "s", "1", "true", "yes")


# ---------------------------------------------------------------- banco
class Banco:
    def __init__(self, arq: Path):
        self.con = sqlite3.connect(arq, check_same_thread=False, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.create_function("setor_pc", 1, setor_do_pc, deterministic=True)   # v3.13
        self.lock = threading.Lock()
        with self.lock:
            self.con.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS filiais (
                    id INTEGER PRIMARY KEY,
                    nome TEXT NOT NULL,
                    operadora TEXT NOT NULL DEFAULT '',
                    circuito TEXT NOT NULL DEFAULT '',
                    velocidade TEXT NOT NULL DEFAULT '',
                    contato TEXT NOT NULL DEFAULT '',
                    obs TEXT NOT NULL DEFAULT '',
                    criado_em TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS hosts (
                    id INTEGER PRIMARY KEY,
                    endereco TEXT NOT NULL UNIQUE,
                    nome TEXT NOT NULL DEFAULT '',
                    ativo INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'NOVO',
                    falhas INTEGER NOT NULL DEFAULT 0,
                    primeira_falha TEXT,
                    ultimo_ping TEXT,
                    ultimo_ms REAL,
                    criado_em TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pings (
                    host_id INTEGER NOT NULL,
                    ts TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    ms REAL
                );
                CREATE INDEX IF NOT EXISTS ix_pings ON pings(ts, host_id);
                CREATE INDEX IF NOT EXISTS ix_pings_host ON pings(host_id, ts);
                CREATE TABLE IF NOT EXISTS eventos (
                    id INTEGER PRIMARY KEY,
                    host_id INTEGER NOT NULL,
                    ts TEXT NOT NULL,
                    tipo TEXT NOT NULL,
                    duracao_s INTEGER,
                    detalhe TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS ix_eventos ON eventos(ts);
                CREATE TABLE IF NOT EXISTS diario (
                    host_id INTEGER NOT NULL,
                    dia TEXT NOT NULL,
                    rodadas INTEGER NOT NULL,
                    rodadas_ok INTEGER NOT NULL,
                    ms_media REAL,
                    ms_max REAL,
                    perda_media REAL,
                    jitter_media REAL,
                    quedas INTEGER NOT NULL DEFAULT 0,
                    fora_s INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (host_id, dia)
                );
                CREATE TABLE IF NOT EXISTS estado (chave TEXT PRIMARY KEY, valor TEXT);
                CREATE TABLE IF NOT EXISTS inventario (
                    id INTEGER PRIMARY KEY,
                    maquina TEXT NOT NULL UNIQUE,
                    host_id INTEGER,
                    dados TEXT NOT NULL,
                    hostname TEXT NOT NULL DEFAULT '',
                    usuario TEXT NOT NULL DEFAULT '',
                    ip TEXT NOT NULL DEFAULT '',
                    gateway TEXT NOT NULL DEFAULT '',
                    instalacao TEXT NOT NULL DEFAULT '',
                    ip_desatualizado INTEGER NOT NULL DEFAULT 0,
                    desinstalar TEXT NOT NULL DEFAULT '',
                    primeiro_envio TEXT NOT NULL,
                    ultima_mudanca TEXT NOT NULL,
                    ultimo_envio TEXT NOT NULL,
                    origem_ip TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS ix_inv_host ON inventario(host_id);
                CREATE INDEX IF NOT EXISTS ix_inv_gw ON inventario(gateway);
                CREATE TABLE IF NOT EXISTS gateways (gateway TEXT PRIMARY KEY, filial_id INTEGER NOT NULL);
                -- v3.3: monitoramento dos PCs (inv_id = inventario.id, o mesmo identificador do PC)
                CREATE TABLE IF NOT EXISTS pc_volumes (
                    inv_id INTEGER NOT NULL, letra TEXT NOT NULL, rotulo TEXT NOT NULL DEFAULT '',
                    sistema TEXT NOT NULL DEFAULT '', tipo TEXT NOT NULL DEFAULT '', modelo TEXT NOT NULL DEFAULT '',
                    barramento TEXT NOT NULL DEFAULT '', total_gb REAL NOT NULL, livre_gb REAL NOT NULL,
                    atualizado TEXT NOT NULL, PRIMARY KEY (inv_id, letra)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS pc_volumes_dia (
                    inv_id INTEGER NOT NULL, letra TEXT NOT NULL, dia TEXT NOT NULL, total_gb REAL NOT NULL,
                    usado_gb REAL NOT NULL, usado_max_gb REAL NOT NULL,
                    PRIMARY KEY (inv_id, letra, dia)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS pc_metricas (
                    inv_id INTEGER NOT NULL, ts TEXT NOT NULL, ram_pct REAL, disco_pct REAL,
                    PRIMARY KEY (inv_id, ts)) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS ix_pcm_ts ON pc_metricas(ts);
                CREATE TABLE IF NOT EXISTS pc_ram_dia (
                    inv_id INTEGER NOT NULL, dia TEXT NOT NULL, soma REAL NOT NULL, n INTEGER NOT NULL,
                    max_pct REAL NOT NULL, PRIMARY KEY (inv_id, dia)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS pc_apps (
                    inv_id INTEGER NOT NULL, chave TEXT NOT NULL, nome TEXT NOT NULL, versao TEXT NOT NULL DEFAULT '',
                    fabricante TEXT NOT NULL DEFAULT '', instalado_em TEXT NOT NULL DEFAULT '',
                    escopo TEXT NOT NULL DEFAULT '', visto_desde TEXT NOT NULL,
                    PRIMARY KEY (inv_id, chave)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS pc_apps_eventos (
                    id INTEGER PRIMARY KEY, inv_id INTEGER NOT NULL, ts TEXT NOT NULL, tipo TEXT NOT NULL,
                    nome TEXT NOT NULL, versao_antes TEXT NOT NULL DEFAULT '', versao TEXT NOT NULL DEFAULT '',
                    fabricante TEXT NOT NULL DEFAULT '');
                CREATE INDEX IF NOT EXISTS ix_pcae_inv ON pc_apps_eventos(inv_id, ts);
                CREATE INDEX IF NOT EXISTS ix_pcae_ts ON pc_apps_eventos(ts);
                -- v3.7: consumo de rede (agente 1.4): um registro por envio (bytes do periodo, MB = 10^6 bytes)
                CREATE TABLE IF NOT EXISTS pc_rede (
                    inv_id INTEGER NOT NULL, ts TEXT NOT NULL, seg INTEGER NOT NULL, rx_mb REAL NOT NULL,
                    tx_mb REAL NOT NULL, rx_pico REAL NOT NULL DEFAULT 0, tx_pico REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (inv_id, ts)) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS ix_pcr_ts ON pc_rede(ts);
                CREATE TABLE IF NOT EXISTS pc_rede_dia (
                    inv_id INTEGER NOT NULL, dia TEXT NOT NULL, seg INTEGER NOT NULL, rx_mb REAL NOT NULL,
                    tx_mb REAL NOT NULL, rx_pico REAL NOT NULL, tx_pico REAL NOT NULL,
                    PRIMARY KEY (inv_id, dia)) WITHOUT ROWID;
                -- v3.7: auditoria (o que mudou no cadastro do PC entre um envio e outro)
                CREATE TABLE IF NOT EXISTS pc_auditoria (
                    id INTEGER PRIMARY KEY, inv_id INTEGER NOT NULL, ts TEXT NOT NULL, categoria TEXT NOT NULL,
                    campo TEXT NOT NULL, antes TEXT NOT NULL DEFAULT '', depois TEXT NOT NULL DEFAULT '');
                CREATE INDEX IF NOT EXISTS ix_pcaud_inv ON pc_auditoria(inv_id, ts);
                CREATE INDEX IF NOT EXISTS ix_pcaud_ts ON pc_auditoria(ts);
                -- v3.11: catalogo de programas (nome sem versao + fabricante), montado com o que os agentes mandam.
                -- permitido=1 vale para todos os PCs; programas_pc = excecao de um PC, que vale no lugar da regra
                -- geral (v3.13: permitido 1 = permitido so naquele PC, 0 = nao permitido so naquele PC)
                CREATE TABLE IF NOT EXISTS programas (
                    id INTEGER PRIMARY KEY, base TEXT NOT NULL COLLATE NOCASE,
                    fabricante TEXT NOT NULL DEFAULT '' COLLATE NOCASE, permitido INTEGER NOT NULL DEFAULT 0,
                    primeiro_visto TEXT NOT NULL, alterado TEXT NOT NULL DEFAULT '', aguardando INTEGER NOT NULL DEFAULT 1,
                    UNIQUE (base, fabricante));
                CREATE TABLE IF NOT EXISTS programas_pc (
                    inv_id INTEGER NOT NULL, programa_id INTEGER NOT NULL, criado_em TEXT NOT NULL,
                    permitido INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (inv_id, programa_id)) WITHOUT ROWID;
                -- v3.13: excecao de um setor (sigla do nome do PC). Vale para os PCs do setor sem excecao propria
                CREATE TABLE IF NOT EXISTS programas_setor (
                    setor TEXT NOT NULL COLLATE NOCASE, programa_id INTEGER NOT NULL, permitido INTEGER NOT NULL,
                    criado_em TEXT NOT NULL, PRIMARY KEY (setor, programa_id)) WITHOUT ROWID;
                -- v3.10: quedas do proprio servidor (nenhuma filial respondeu na rodada). fim NULL = em andamento
                CREATE TABLE IF NOT EXISTS servidor_quedas (
                    id INTEGER PRIMARY KEY, inicio TEXT NOT NULL, ultima TEXT NOT NULL, fim TEXT,
                    rodadas INTEGER NOT NULL, duracao_s INTEGER);
                CREATE INDEX IF NOT EXISTS ix_srvq ON servidor_quedas(inicio);
                -- v3.8: servicos do Windows. Lista: inv_id 0 = todos os PCs, senao so aquele PC
                CREATE TABLE IF NOT EXISTS servicos_lista (
                    inv_id INTEGER NOT NULL DEFAULT 0, nome TEXT NOT NULL COLLATE NOCASE, criado_em TEXT NOT NULL,
                    PRIMARY KEY (inv_id, nome)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS pc_servicos (
                    inv_id INTEGER NOT NULL, nome TEXT NOT NULL COLLATE NOCASE, exibicao TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL, inicio TEXT NOT NULL DEFAULT '', desde TEXT NOT NULL, atualizado TEXT NOT NULL,
                    PRIMARY KEY (inv_id, nome)) WITHOUT ROWID;
                -- pedidos de reinicio: ficam mesmo se o PC for removido (registro de quem pediu o que)
                CREATE TABLE IF NOT EXISTS pc_comandos (
                    id INTEGER PRIMARY KEY, inv_id INTEGER NOT NULL, hostname TEXT NOT NULL DEFAULT '',
                    tipo TEXT NOT NULL, servico TEXT NOT NULL, pedido_em TEXT NOT NULL,
                    pedido_por TEXT NOT NULL DEFAULT '', pedido_ip TEXT NOT NULL DEFAULT '', situacao TEXT NOT NULL,
                    entregue_em TEXT, concluido_em TEXT, mensagem TEXT NOT NULL DEFAULT '',
                    versao TEXT NOT NULL DEFAULT '');
                CREATE INDEX IF NOT EXISTS ix_pccmd_inv ON pc_comandos(inv_id, situacao);
                """
            )
            # migracoes v1 -> v2 -> v3: colunas novas
            col_h = {r[1] for r in self.con.execute("PRAGMA table_info(hosts)")}
            for c, t in (("operadora", "TEXT NOT NULL DEFAULT ''"), ("circuito", "TEXT NOT NULL DEFAULT ''"),
                         ("velocidade", "TEXT NOT NULL DEFAULT ''"), ("contato", "TEXT NOT NULL DEFAULT ''"),
                         ("obs", "TEXT NOT NULL DEFAULT ''"), ("filial_id", "INTEGER"),
                         ("tipo", "TEXT NOT NULL DEFAULT ''"), ("principal", "INTEGER NOT NULL DEFAULT 0"),
                         ("alarme", "INTEGER NOT NULL DEFAULT 0"), ("ultimo_perda", "REAL"),
                         ("ultimo_jitter", "REAL"), ("origem", "TEXT NOT NULL DEFAULT ''")):
                if c not in col_h:
                    self.con.execute(f"ALTER TABLE hosts ADD COLUMN {c} {t}")
            self.con.execute("CREATE INDEX IF NOT EXISTS ix_hosts_filial ON hosts(filial_id)")
            # v3.2 -> v3.3: ultima foto do monitoramento (memoria, processos) e impressao da lista de programas
            col_i = {r[1] for r in self.con.execute("PRAGMA table_info(inventario)")}
            # v3.9: nome_usuario = nome do usuario (desde a v3.12 gravado pelo Chamados TI); o agente nunca grava aqui
            for c, t in (("mon", "TEXT"), ("mon_ts", "TEXT"), ("apps_hash", "TEXT NOT NULL DEFAULT ''"),
                         ("nome_usuario", "TEXT NOT NULL DEFAULT ''")):
                if c not in col_i:
                    self.con.execute(f"ALTER TABLE inventario ADD COLUMN {c} {t}")
            col_p = {r[1] for r in self.con.execute("PRAGMA table_info(pings)")}
            for c, t in (("enviados", "INTEGER"), ("recebidos", "INTEGER"), ("perda", "REAL"), ("jitter", "REAL")):
                if c not in col_p:
                    self.con.execute(f"ALTER TABLE pings ADD COLUMN {c} {t}")
            self.con.execute("UPDATE pings SET enviados=1, recebidos=ok, perda=CASE WHEN ok=1 THEN 0 ELSE 100 END "
                             "WHERE enviados IS NULL")
            # v3.11: base = nome sem versao (chave do catalogo junto com o fabricante); aviso na instalacao
            if "base" not in {r[1] for r in self.con.execute("PRAGMA table_info(pc_apps)")}:
                self.con.execute("ALTER TABLE pc_apps ADD COLUMN base TEXT NOT NULL DEFAULT ''")
            if "nao_permitido" not in {r[1] for r in self.con.execute("PRAGMA table_info(pc_apps_eventos)")}:
                self.con.execute("ALTER TABLE pc_apps_eventos ADD COLUMN nao_permitido INTEGER NOT NULL DEFAULT 0")
            # v3.14: desinstalar pelo painel (agente 1.6): como cada programa desinstala sem ninguem no PC
            # ('msi', 'silencioso' ou '') e a versao do programa no pedido
            if "remover" not in {r[1] for r in self.con.execute("PRAGMA table_info(pc_apps)")}:
                self.con.execute("ALTER TABLE pc_apps ADD COLUMN remover TEXT NOT NULL DEFAULT ''")
            if "versao" not in {r[1] for r in self.con.execute("PRAGMA table_info(pc_comandos)")}:
                self.con.execute("ALTER TABLE pc_comandos ADD COLUMN versao TEXT NOT NULL DEFAULT ''")
            # v3.13: excecao nos dois sentidos. As excecoes que ja existem ficam como estao: permitido neste PC
            if "permitido" not in {r[1] for r in self.con.execute("PRAGMA table_info(programas_pc)")}:
                self.con.execute("ALTER TABLE programas_pc ADD COLUMN permitido INTEGER NOT NULL DEFAULT 1")
            # v3.13: programa novo fica "aguardando definicao". Na primeira vez: quem ja foi decidido (permitido, ou
            # mudado por alguem: alterado preenchido) sai do aguardando; o que entrou sozinho e ninguem mexeu fica.
            if "aguardando" not in {r[1] for r in self.con.execute("PRAGMA table_info(programas)")}:
                self.con.execute("ALTER TABLE programas ADD COLUMN aguardando INTEGER NOT NULL DEFAULT 1")
                n = self.con.execute("UPDATE programas SET aguardando=0 WHERE permitido=1 OR alterado<>''").rowcount
                log.info("Programas: %d ja decidido(s); os outros ficam aguardando definicao", n)
            for r in self.con.execute("SELECT inv_id, chave, nome FROM pc_apps WHERE base=''").fetchall():
                self.con.execute("UPDATE pc_apps SET base=? WHERE inv_id=? AND chave=?",
                                 (nome_base(r["nome"]), r["inv_id"], r["chave"]))
            self.con.execute("INSERT OR IGNORE INTO programas (base, fabricante, primeiro_visto) "
                             "SELECT base, fabricante, MIN(visto_desde) FROM pc_apps GROUP BY base, fabricante")
            # v3.12: lista travada de tipos de dispositivo. Primeira vez: a lista padrao. Sempre: tipo em uso que
            # nao esta na lista (digitado a mao antes da v3.12) entra nela; o dispositivo nao muda.
            self.con.execute("CREATE TABLE IF NOT EXISTS tipos_dispositivo (nome TEXT PRIMARY KEY COLLATE NOCASE, "
                             "ordem INTEGER NOT NULL, criado_em TEXT NOT NULL)")
            if not self.con.execute("SELECT 1 FROM tipos_dispositivo LIMIT 1").fetchone():
                for i, tp in enumerate(TIPOS_PADRAO):
                    self.con.execute("INSERT OR IGNORE INTO tipos_dispositivo VALUES (?,?,?)", (tp, i, agora()))
            for r in self.con.execute("SELECT DISTINCT TRIM(tipo) t FROM hosts WHERE TRIM(tipo) <> '' "
                                      "ORDER BY 1").fetchall():
                if not self.con.execute("SELECT 1 FROM tipos_dispositivo WHERE nome=?", (r["t"],)).fetchone():
                    self.con.execute("INSERT INTO tipos_dispositivo VALUES (?, (SELECT COALESCE(MAX(ordem), 0) + 1 "
                                     "FROM tipos_dispositivo), ?)", (r["t"], agora()))
                    log.info("Tipos: '%s' (ja usado em dispositivo) entrou na lista", r["t"])
            # v3.17: identificadores de PC repetidos (UUID de fabrica igual em mais de um PC)
            self.con.execute("CREATE TABLE IF NOT EXISTS maquinas_repetidas (maquina TEXT PRIMARY KEY, "
                             "desde TEXT NOT NULL, origem TEXT NOT NULL)")
            for m in UUIDS_GENERICOS:
                self.con.execute("INSERT OR IGNORE INTO maquinas_repetidas VALUES (?,?,'lista')", (m, agora()))
            # v3 -> v3.1: localizacao da filial (CEP, endereco, coordenadas para o mapa)
            col_f = {r[1] for r in self.con.execute("PRAGMA table_info(filiais)")}
            for c, t in (("cep", "TEXT NOT NULL DEFAULT ''"), ("local", "TEXT NOT NULL DEFAULT ''"),
                         ("lat", "REAL"), ("lon", "REAL")):
                if c not in col_f:
                    self.con.execute(f"ALTER TABLE filiais ADD COLUMN {c} {t}")
            # v2 -> v3: cada host antigo vira uma filial com o roteador principal
            antigos = self.con.execute("SELECT * FROM hosts WHERE filial_id IS NULL").fetchall()
            for h in antigos:
                cur = self.con.execute(
                    "INSERT INTO filiais (nome, operadora, circuito, velocidade, contato, obs, criado_em) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (h["nome"] or h["endereco"], h["operadora"], h["circuito"], h["velocidade"], h["contato"],
                     h["obs"], h["criado_em"]))
                ult = self.con.execute("SELECT perda, jitter FROM pings WHERE host_id=? ORDER BY ts DESC LIMIT 1",
                                       (h["id"],)).fetchone()
                self.con.execute("UPDATE hosts SET filial_id=?, tipo=?, principal=1, alarme=1, nome='', "
                                 "ultimo_perda=?, ultimo_jitter=? WHERE id=?",
                                 (cur.lastrowid, TIPO_PRINCIPAL, ult["perda"] if ult else None,
                                  ult["jitter"] if ult else None, h["id"]))
            if antigos:
                log.info("Migracao v3: %d host(s) antigo(s) viraram filial com roteador principal", len(antigos))

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            return self.con.execute(sql, args).lastrowid

    def agregar_dia(self, dia: str, intervalo: int, intervalo_pcs: int = None):
        """Recalcula o resumo do dia (todos os dispositivos) a partir dos pings."""
        intervalo_pcs = intervalo_pcs or intervalo
        fim = (date.fromisoformat(dia) + timedelta(days=1)).isoformat()
        with self.lock:
            self.con.execute(
                """
                INSERT OR REPLACE INTO diario
                    (host_id, dia, rodadas, rodadas_ok, ms_media, ms_max, perda_media, jitter_media, quedas, fora_s)
                SELECT p.host_id, ?, COUNT(*), SUM(p.ok),
                       AVG(CASE WHEN p.ok=1 THEN p.ms END), MAX(CASE WHEN p.ok=1 THEN p.ms END),
                       AVG(p.perda), AVG(CASE WHEN p.ok=1 THEN p.jitter END),
                       (SELECT COUNT(*) FROM eventos e WHERE e.host_id=p.host_id AND e.tipo='CAIU'
                         AND e.ts >= ? AND e.ts < ?),
                       (COUNT(*) - SUM(p.ok)) * (CASE WHEN h.origem='agente' THEN ? ELSE ? END)
                FROM pings p LEFT JOIN hosts h ON h.id=p.host_id
                WHERE p.ts >= ? AND p.ts < ? GROUP BY p.host_id
                """, (dia, dia, fim, intervalo_pcs, intervalo, dia, fim))


# ---------------------------------------------------------------- ping
def pingar(endereco: str, n: int, timeout_ms: int):
    """n pings. Retorna dict(enviados, recebidos, ms medio, perda %, jitter ms).
    'Host de destino inacessivel' vindo do roteador volta com codigo 0 no
    Windows, por isso conta as linhas de resposta com tempo, nao o codigo."""
    cmd = ["ping", "-n", str(n), "-w", str(timeout_ms), endereco]
    tempos = []
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=n * (timeout_ms / 1000 + 1) + 10,
                           creationflags=CREATE_NO_WINDOW)
        saida = r.stdout.decode("cp850", errors="replace")
        tempos = [float(t) for t in RE_TEMPO.findall(saida)][:n]
    except subprocess.TimeoutExpired:
        pass
    rec = len(tempos)
    jitter = None
    if rec >= 2:
        jitter = sum(abs(a - b) for a, b in zip(tempos, tempos[1:])) / (rec - 1)
    elif rec == 1:
        jitter = 0.0
    return dict(enviados=n, recebidos=rec, ms=sum(tempos) / rec if rec else None,
                perda=100.0 * (n - rec) / n, jitter=jitter)


# ---------------------------------------------------------------- monitor
class Monitor(threading.Thread):
    def __init__(self, cfg: Config, db: Banco):
        super().__init__(daemon=True, name="monitor")
        self.cfg, self.db = cfg, db
        self.parar = threading.Event()
        self.acordar = threading.Event()
        self.ultima_rodada = None
        self.duracao_rodada = None
        self.ultima_limpeza = 0.0
        self.dia_atual = date.today().isoformat()
        # v3.10: rodadas seguidas sem resposta de nenhuma filial (problema do servidor, nao das filiais)
        self.perdidas, self.perdida_ini, self.queda_id = 0, None, None

    def run(self):
        log.info("Monitor iniciado: intervalo %ss, %d pings por rodada, alarme com %d rodadas sem resposta",
                 self.cfg.intervalo, self.cfg.pings_por_rodada, self.cfg.falhas_para_alerta)
        self.recalcular_diario()
        self.fechar_queda_aberta()
        while not self.parar.is_set():
            inicio = time.monotonic()
            try:
                self.rodada()
                self.virada_de_dia()
                self.limpar_historico()
            except Exception:
                log.exception("Erro na rodada de ping")
            self.duracao_rodada = round(time.monotonic() - inicio, 1)
            if self.duracao_rodada > self.cfg.intervalo:
                log.warning("Rodada levou %.0fs, mais que o intervalo de %ss", self.duracao_rodada, self.cfg.intervalo)
            espera = max(1.0, self.cfg.intervalo - (time.monotonic() - inicio))
            self.acordar.wait(espera)
            self.acordar.clear()

    def recalcular_diario(self):
        dias = [r["d"] for r in self.db.q("SELECT DISTINCT substr(ts,1,10) d FROM pings")]
        for d in dias:
            self.db.agregar_dia(d, self.cfg.intervalo, self.cfg.intervalo_pcs)
        if dias:
            log.info("Resumo diario recalculado: %d dia(s)", len(dias))

    def virada_de_dia(self):
        hoje = date.today().isoformat()
        if hoje != self.dia_atual:
            self.db.agregar_dia(self.dia_atual, self.cfg.intervalo, self.cfg.intervalo_pcs)
            self.dia_atual = hoje

    def limpar_historico(self):
        if self.ultima_limpeza and time.monotonic() - self.ultima_limpeza < 6 * 3600:
            return
        self.ultima_limpeza = time.monotonic()
        corte = (datetime.now() - timedelta(days=self.cfg.dias_historico)).strftime(FMT)
        self.db.x("DELETE FROM pings WHERE ts < ?", (corte,))
        self.db.x("DELETE FROM pc_metricas WHERE ts < ?", (corte,))
        self.db.x("DELETE FROM pc_rede WHERE ts < ?", (corte,))

    def rodada(self):
        # PCs do agente (so registro) sao pingados a cada intervalo_pcs; o resto a cada rodada
        limite = (datetime.now() - timedelta(seconds=self.cfg.intervalo_pcs - self.cfg.intervalo / 2)).strftime(FMT)
        hosts = self.db.q("SELECT * FROM hosts WHERE ativo = 1 AND (origem <> 'agente' OR ultimo_ping IS NULL "
                          "OR ultimo_ping <= ?)", (limite,))
        if hosts:
            with ThreadPoolExecutor(max_workers=min(64, len(hosts))) as ex:
                resultados = list(ex.map(
                    lambda h: pingar(h["endereco"], self.cfg.pings_por_rodada, self.cfg.timeout_ms), hosts))
            ts = agora()
            if self.servidor_sem_rede(hosts, resultados):
                self.rodada_perdida(ts)  # nada e gravado para nenhum dispositivo
            else:
                self.rede_voltou(ts)
                for h, r in zip(hosts, resultados):
                    self.registrar(h, r, ts)
                self.db.agregar_dia(ts[:10], self.cfg.intervalo, self.cfg.intervalo_pcs)
        self.ultima_rodada = agora()

    # ------------------------------------------------ v3.10: queda do proprio servidor
    @staticmethod
    def servidor_sem_rede(hosts, resultados):
        """Nenhum roteador principal respondeu nesta rodada (com 2 filiais ou mais): quem esta sem rede e o
        servidor, nao as filiais. Com 1 filial so nao da para separar e a rodada vale normalmente."""
        principais = [(h, r) for h, r in zip(hosts, resultados) if h["principal"] and h["filial_id"]]
        if len({h["filial_id"] for h, _ in principais}) < 2:
            return False
        return not any(r["recebidos"] > 0 for _, r in principais)

    def rodada_perdida(self, ts):
        self.perdidas += 1
        self.perdida_ini = self.perdida_ini or ts
        if self.perdidas == 1:
            log.info("Rodada descartada: nenhuma filial respondeu (as filiais nao sao marcadas)")
        if self.queda_id:
            self.db.x("UPDATE servidor_quedas SET ultima=?, rodadas=? WHERE id=?", (ts, self.perdidas, self.queda_id))
        elif self.perdidas >= self.cfg.falhas_para_alerta:
            self.queda_id = self.db.x("INSERT INTO servidor_quedas (inicio, ultima, rodadas) VALUES (?,?,?)",
                                      (self.perdida_ini, ts, self.perdidas))
            log.warning("SERVIDOR SEM REDE: nenhuma filial responde desde %s; as filiais nao estao sendo marcadas "
                        "como fora e o periodo nao conta na disponibilidade", self.perdida_ini)

    def rede_voltou(self, ts):
        if self.queda_id:
            dur = int((datetime.strptime(ts, FMT) - datetime.strptime(self.perdida_ini, FMT)).total_seconds())
            self.db.x("UPDATE servidor_quedas SET fim=?, duracao_s=? WHERE id=?", (ts, dur, self.queda_id))
            log.warning("SERVIDOR VOLTOU: filiais respondendo de novo depois de %s (%d rodada(s) descartada(s))",
                        fmt_duracao(dur), self.perdidas)
        elif self.perdidas:
            log.info("%d rodada(s) descartada(s) sem nenhuma filial respondendo (curto demais para contar como "
                     "queda do servidor)", self.perdidas)
        self.perdidas, self.perdida_ini, self.queda_id = 0, None, None

    def fechar_queda_aberta(self):
        """Programa parado no meio de uma queda do servidor: fecha na ultima rodada sem resposta."""
        abertas = self.db.q("SELECT id, inicio, ultima FROM servidor_quedas WHERE fim IS NULL")
        for r in abertas:
            dur = int((datetime.strptime(r["ultima"], FMT) - datetime.strptime(r["inicio"], FMT)).total_seconds())
            self.db.x("UPDATE servidor_quedas SET fim=ultima, duracao_s=? WHERE id=?", (dur, r["id"]))
            log.info("Queda do servidor de %s fechada em %s (monitor foi parado durante a queda)", r["inicio"], r["ultima"])

    def queda_servidor(self):
        if not self.queda_id:
            return None
        return dict(desde=self.perdida_ini, rodadas=self.perdidas)

    def registrar(self, h, r, ts):
        atual = self.db.q("SELECT * FROM hosts WHERE id = ?", (h["id"],))
        if not atual or not atual[0]["ativo"]:
            return  # removido/pausado durante a rodada
        h = atual[0]
        ok = r["recebidos"] > 0
        self.db.x("INSERT INTO pings (host_id, ts, ok, ms, enviados, recebidos, perda, jitter) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (h["id"], ts, int(ok), r["ms"], r["enviados"], r["recebidos"], r["perda"], r["jitter"]))
        status_ant = h["status"]
        registro = h["origem"] == "agente"  # PC do agente: muda o status, mas nao gera queda/retorno
        if ok:
            falhas, primeira, status = 0, None, "OK"
            if status_ant == "FORA" and not registro:
                ini = datetime.strptime(h["primeira_falha"], FMT)
                dur = int((datetime.strptime(ts, FMT) - ini).total_seconds())
                self.db.x("INSERT INTO eventos (host_id, ts, tipo, duracao_s) VALUES (?,?,?,?)",
                          (h["id"], ts, "VOLTOU", dur))
                log.warning("VOLTOU: %s (%s) depois de %s", h["tipo"] or h["nome"], h["endereco"], fmt_duracao(dur))
        else:
            falhas = h["falhas"] + 1
            primeira = h["primeira_falha"] if h["falhas"] else ts
            if status_ant == "FORA":
                status = "FORA"
            elif falhas >= self.cfg.falhas_para_alerta and registro:
                status = "FORA"
            elif falhas >= self.cfg.falhas_para_alerta:
                status = "FORA"
                self.db.x("INSERT INTO eventos (host_id, ts, tipo) VALUES (?,?,?)", (h["id"], ts, "CAIU"))
                log.warning("CAIU: %s (%s)", h["tipo"] or h["nome"], h["endereco"])
            else:
                status = "FALHANDO"
        self.db.x("UPDATE hosts SET status=?, falhas=?, primeira_falha=?, ultimo_ping=?, ultimo_ms=?, "
                  "ultimo_perda=?, ultimo_jitter=? WHERE id=?",
                  (status, falhas, primeira, ts, r["ms"], r["perda"], r["jitter"], h["id"]))


# ---------------------------------------------------------------- consultas
def resumo_periodo(db: Banco, dia_ini: str, dia_fim: str):
    """Disponibilidade e medias por dispositivo entre dia_ini e dia_fim (inclusive), pelo resumo diario."""
    linhas = db.q(
        "SELECT host_id, SUM(rodadas) rod, SUM(rodadas_ok) ok, SUM(quedas) quedas, SUM(fora_s) fora_s, "
        "SUM(ms_media*rodadas_ok)/NULLIF(SUM(CASE WHEN ms_media IS NOT NULL THEN rodadas_ok END),0) ms, "
        "SUM(perda_media*rodadas)/SUM(rodadas) perda "
        "FROM diario WHERE dia >= ? AND dia <= ? GROUP BY host_id", (dia_ini, dia_fim))
    return {r["host_id"]: r for r in linhas}


def mes_limites(mes: str):
    ini = date.fromisoformat(mes + "-01")
    prox = (ini.replace(day=28) + timedelta(days=4)).replace(day=1)
    return ini, prox - timedelta(days=1)


def mes_anterior(mes: str):
    ini, _ = mes_limites(mes)
    return (ini - timedelta(days=1)).strftime("%Y-%m")


def ler_mes(qs):
    m = (qs.get("mes") or [""])[0]
    return m if re.fullmatch(r"\d{4}-\d{2}", m) else date.today().strftime("%Y-%m")


def dispositivo_publico(h):
    return dict(id=h["id"], filial_id=h["filial_id"], tipo=h["tipo"], nome=h["nome"], endereco=h["endereco"],
                principal=bool(h["principal"]), alarme=bool(h["alarme"]), ativo=bool(h["ativo"]),
                status=h["status"] if h["ativo"] else "PAUSADO", falhas=h["falhas"],
                fora_desde=h["primeira_falha"] if h["status"] == "FORA" and h["ativo"] else None,
                ultimo_ping=h["ultimo_ping"], ultimo_ms=h["ultimo_ms"], perda=h["ultimo_perda"],
                jitter=h["ultimo_jitter"], origem=h["origem"] or "")


# v3.15: PC com agente que nao responde ao ping (firewall do Windows bloqueia o ping de entrada) mas mandou
# dados ha pouco esta ligado: aparece ONLINE em vez de FORA/FALHANDO. Janela = 2x intervalo_metricas_min
# (ajustada ao ligar). So na hora de mostrar: o ping continua gravado como falhou.
JANELA_ONLINE_MIN = 30


def status_pc(status, ultimo_envio):
    """Status do dispositivo que tem agente: FORA/FALHANDO vira ONLINE se o agente enviou dentro da janela."""
    if status in ("FORA", "FALHANDO") and ultimo_envio:
        if ultimo_envio >= (datetime.now() - timedelta(minutes=JANELA_ONLINE_MIN)).strftime(FMT):
            return "ONLINE"
    return status


def carregar_filiais(db: Banco):
    filiais = db.q("SELECT * FROM filiais ORDER BY nome COLLATE NOCASE")
    hosts = db.q("SELECT * FROM hosts ORDER BY principal DESC, tipo COLLATE NOCASE, nome COLLATE NOCASE, endereco")
    por_filial = {}
    inv = {r["host_id"]: r for r in db.q("SELECT id, host_id, hostname, nome_usuario, ultimo_envio, ip_desatualizado "
                                         "FROM inventario WHERE host_id IS NOT NULL")}
    for h in hosts:
        d = dispositivo_publico(h)
        d["agente"] = inv.get(h["id"])
        if d["agente"] and d["ativo"]:
            d["status"] = status_pc(d["status"], d["agente"]["ultimo_envio"])
            if d["status"] == "ONLINE":
                d["fora_desde"] = None
        por_filial.setdefault(h["filial_id"], []).append(d)
    for f in filiais:
        f["dispositivos"] = por_filial.get(f["id"], [])
        f["principal"] = next((d for d in f["dispositivos"] if d["principal"]), None)
        p = f["principal"]
        f["status"] = p["status"] if p else "SEM ROTEADOR"
    return filiais


def calcular_alarmes(filiais):
    """Dispositivos FORA com alarme ligado. Se o roteador principal da filial
    esta FORA, os outros dispositivos dela nao geram alarme separado."""
    alarmes = []
    for f in filiais:
        p = f["principal"]
        principal_fora = p is not None and p["status"] == "FORA"
        for d in f["dispositivos"]:
            if d["status"] != "FORA" or not d["alarme"] or d["origem"] == "agente":
                continue
            if principal_fora and not d["principal"]:
                continue
            outros = sum(1 for x in f["dispositivos"] if x["id"] != d["id"] and x["origem"] != "agente" and x["status"] in ("FORA", "FALHANDO")) \
                if d["principal"] else 0
            alarmes.append(dict(chave=f"{d['id']}|{d['fora_desde']}", host_id=d["id"], filial_id=f["id"],
                                filial=f["nome"], tipo=d["tipo"], nome=d["nome"], endereco=d["endereco"],
                                fora_desde=d["fora_desde"], principal=d["principal"], outros_sem_resposta=outros))
    return alarmes


def dados_status(db: Banco, monitor):
    filiais = carregar_filiais(db)
    return dict(alarmes=calcular_alarmes(filiais), ultima_rodada=monitor.ultima_rodada,
                servidor_sem_rede=monitor.queda_servidor(),
                fora=sum(1 for f in filiais for d in f["dispositivos"] if d["status"] == "FORA" and d["origem"] != "agente"),
                agora=agora())


def dados_geral(db: Banco, cfg: Config, mes: str):
    hoje = date.today()
    filiais = carregar_filiais(db)
    r_hoje = resumo_periodo(db, hoje.isoformat(), hoje.isoformat())
    r_7 = resumo_periodo(db, (hoje - timedelta(days=6)).isoformat(), hoje.isoformat())
    r_30 = resumo_periodo(db, (hoje - timedelta(days=29)).isoformat(), hoje.isoformat())
    ini, fim = mes_limites(mes)
    r_mes = resumo_periodo(db, ini.isoformat(), fim.isoformat())
    cal_ini = min(ini, hoje - timedelta(days=29)).isoformat()
    cal = {}
    for r in db.q("SELECT d.host_id, d.dia, d.rodadas, d.rodadas_ok, d.quedas FROM diario d "
                  "JOIN hosts h ON h.id=d.host_id AND h.principal=1 WHERE d.dia >= ? AND d.dia <= ?",
                  (cal_ini, max(fim, hoje).isoformat())):
        cal.setdefault(r["host_id"], {})[r["dia"]] = dict(d=disp(r["rodadas"], r["rodadas_ok"]), q=r["quedas"])
    ult30 = [(hoje - timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
    for f in filiais:
        p = f["principal"]
        pid = p["id"] if p else None
        for nome, r in (("hoje", r_hoje), ("d7", r_7), ("d30", r_30), ("mes", r_mes)):
            x = r.get(pid)
            f["disp_" + nome] = disp(x["rod"], x["ok"]) if x else None
        f["quedas_30"] = (r_30.get(pid) or {}).get("quedas") or 0
        c = cal.get(pid, {})
        f["calendario"] = {k: v for k, v in c.items() if ini.isoformat() <= k <= fim.isoformat()}
        f["ult30"] = [dict(dia=d, d=(c.get(d) or {}).get("d")) for d in ult30]
        rede = [d for d in f["dispositivos"] if d["origem"] != "agente"]  # PCs do agente sao so registro
        f["qtd_ok"] = sum(1 for d in rede if d["status"] == "OK")
        f["qtd_ativos"] = sum(1 for d in rede if d["ativo"])
        f["qtd_pcs"] = len(f["dispositivos"]) - len(rede)
        f["pcs_ok"] = sum(1 for d in f["dispositivos"] if d["origem"] == "agente" and d["status"] in ("OK", "ONLINE"))
    eventos = db.q("SELECT e.ts, e.tipo, e.duracao_s, h.id host_id, h.tipo dtipo, h.nome dnome, h.endereco, "
                   "h.principal, f.id filial_id, f.nome filial FROM eventos e JOIN hosts h ON h.id=e.host_id "
                   "LEFT JOIN filiais f ON f.id=h.filial_id ORDER BY e.ts DESC, e.id DESC LIMIT 40")
    eventos += eventos_servidor(db, 40)
    pcs_np = len(nao_permitidos(db))
    prog_ag = db.q("SELECT COUNT(*) n FROM programas WHERE aguardando=1")[0]["n"]   # v3.13
    eventos.sort(key=lambda e: e["ts"], reverse=True)
    eventos = eventos[:40]
    for e in eventos:
        e["duracao"] = fmt_duracao(e["duracao_s"])
    return dict(filiais=filiais, eventos=eventos, mes=mes, dias_mes=fim.day, hoje=hoje.isoformat(),
                pcs_nao_permitido=pcs_np, programas_aguardando=prog_ag)


def eventos_servidor(db, limite):
    """v3.10: quedas do proprio servidor no formato da lista de eventos (servidor=True, sem filial)."""
    ev = []
    for s in db.q("SELECT inicio, fim, duracao_s FROM servidor_quedas ORDER BY inicio DESC LIMIT ?", (limite,)):
        ev.append(dict(ts=s["inicio"], tipo="CAIU", duracao_s=None, servidor=True))
        if s["fim"]:
            ev.append(dict(ts=s["fim"], tipo="VOLTOU", duracao_s=s["duracao_s"], servidor=True))
    return ev


def quedas_servidor(db, de, ate):
    """Quedas do servidor que tocam o periodo [de, ate] (textos FMT). A aberta vai ate agora."""
    return db.q("SELECT id, inicio, COALESCE(fim, ?) fim, fim IS NULL aberta, rodadas, duracao_s FROM servidor_quedas "
                "WHERE inicio <= ? AND COALESCE(fim, ?) >= ? ORDER BY inicio", (agora(), ate, agora(), de))


def dados_filial(db: Banco, fid: int, mes: str):
    filiais = [f for f in carregar_filiais(db) if f["id"] == fid]
    if not filiais:
        return None
    f = filiais[0]
    desde = (datetime.now() - timedelta(hours=24)).strftime(FMT)
    ids = [d["id"] for d in f["dispositivos"]]
    if ids:
        marc = ",".join("?" * len(ids))
        d24 = {r["host_id"]: r for r in db.q(
            f"SELECT host_id, COUNT(*) rod, SUM(ok) ok, AVG(CASE WHEN ok=1 THEN ms END) ms FROM pings "
            f"WHERE ts >= ? AND host_id IN ({marc}) GROUP BY host_id", (desde, *ids))}
        for d in f["dispositivos"]:
            x = d24.get(d["id"])
            d["disp_24h"] = disp(x["rod"], x["ok"]) if x else None
            d["ms_24h"] = x["ms"] if x else None
    ini, fim = mes_limites(mes)
    p = f["principal"]
    dias = []
    if p:
        dias = db.q("SELECT * FROM diario WHERE host_id=? AND dia >= ? AND dia <= ? ORDER BY dia",
                    (p["id"], ini.isoformat(), fim.isoformat()))
        for d in dias:
            d["disp"] = disp(d["rodadas"], d["rodadas_ok"])
            d["fora"] = fmt_duracao(d["fora_s"])
    r_mes = resumo_periodo(db, ini.isoformat(), fim.isoformat()).get(p["id"]) if p else None
    eventos = []
    if ids:
        eventos = db.q(f"SELECT e.ts, e.tipo, e.duracao_s, h.id host_id, h.tipo dtipo, h.nome dnome, h.endereco, "
                       f"h.principal FROM eventos e JOIN hosts h ON h.id=e.host_id WHERE e.host_id IN ({marc}) "
                       f"AND e.ts >= ? ORDER BY e.ts DESC, e.id DESC LIMIT 300",
                       (*ids, (date.today() - timedelta(days=90)).isoformat()))
        for e in eventos:
            e["duracao"] = fmt_duracao(e["duracao_s"])
    return dict(filial=f, dias=dias, mes=mes, dias_mes=fim.day, eventos=eventos, hoje=date.today().isoformat(),
                disp_mes=disp(r_mes["rod"], r_mes["ok"]) if r_mes else None)


def ler_data(s):
    s = (s or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def dados_serie(db: Banco, cfg: Config, hid: int, qs):
    h = db.q("SELECT * FROM hosts WHERE id=?", (hid,))
    if not h:
        return None
    de, ate = ler_data((qs.get("de") or [""])[0]), ler_data((qs.get("ate") or [""])[0])
    if not (de and ate and ate > de):
        try:
            horas = min(24 * 31, max(0.25, float((qs.get("horas") or ["24"])[0])))
        except ValueError:
            horas = 24.0
        ate = datetime.now()
        de = ate - timedelta(hours=horas)
    if (ate - de).days > 31:
        de = ate - timedelta(days=31)
    segundos = (ate - de).total_seconds()
    alvo = max(cfg.intervalo, segundos / 240)
    balde = next((b for b in BALDES if b >= alvo), BALDES[-1])
    serie = db.q(
        "SELECT datetime((CAST(strftime('%s', ts) AS INTEGER) / ?) * ?, 'unixepoch') t, COUNT(*) n, SUM(ok) ok, "
        "AVG(CASE WHEN ok=1 THEN ms END) ms, MIN(CASE WHEN ok=1 THEN ms END) ms_min, "
        "MAX(CASE WHEN ok=1 THEN ms END) ms_max, AVG(perda) perda, AVG(CASE WHEN ok=1 THEN jitter END) jitter "
        "FROM pings WHERE host_id=? AND ts >= ? AND ts <= ? GROUP BY 1 ORDER BY 1",
        (balde, balde, hid, de.strftime(FMT), ate.strftime(FMT)))
    for s in serie:
        s["disp"] = disp(s["n"], s["ok"])
    # v3.10: intervalos sem medicao porque o servidor estava sem rede viram pontos vazios marcados
    tem = {s["t"] for s in serie}
    for q in quedas_servidor(db, de.strftime(FMT), ate.strftime(FMT)):
        a = max(datetime.strptime(q["inicio"], FMT), de)
        b = min(datetime.strptime(q["fim"], FMT), ate)
        k = (calendar.timegm(a.timetuple()) // balde) * balde
        while k <= calendar.timegm(b.timetuple()):
            tb = datetime.fromtimestamp(k, timezone.utc).strftime(FMT)
            if tb not in tem:
                tem.add(tb)
                serie.append(dict(t=tb, n=0, ok=0, ms=None, ms_min=None, ms_max=None, perda=None, jitter=None,
                                  disp=None, servidor=True))
            k += balde
    serie.sort(key=lambda s: s["t"])
    r = db.q("SELECT COUNT(*) rod, SUM(ok) ok, AVG(CASE WHEN ok=1 THEN ms END) ms, "
             "MAX(CASE WHEN ok=1 THEN ms END) ms_max, AVG(perda) perda, AVG(CASE WHEN ok=1 THEN jitter END) jitter "
             "FROM pings WHERE host_id=? AND ts >= ? AND ts <= ?", (hid, de.strftime(FMT), ate.strftime(FMT)))[0]
    return dict(host=dispositivo_publico(h[0]), serie=serie, balde=balde, de=de.strftime(FMT), ate=ate.strftime(FMT),
                periodo=dict(disp=disp(r["rod"], r["ok"]), ms=r["ms"], ms_max=r["ms_max"], perda=r["perda"],
                             jitter=r["jitter"], rodadas=r["rod"]))


def dados_relatorio(db: Banco, cfg: Config, mes: str):
    ini, fim = mes_limites(mes)
    ant = mes_anterior(mes)
    aini, afim = mes_limites(ant)
    atual = resumo_periodo(db, ini.isoformat(), fim.isoformat())
    anterior = resumo_periodo(db, aini.isoformat(), afim.isoformat())
    linhas, ops = [], {}
    for f in carregar_filiais(db):
        p = f["principal"]
        a = atual.get(p["id"]) if p else None
        b = anterior.get(p["id"]) if p else None
        da = disp(a["rod"], a["ok"]) if a else None
        db_ = disp(b["rod"], b["ok"]) if b else None
        linhas.append(dict(
            id=f["id"], nome=f["nome"], operadora=f["operadora"], disp=da, disp_ant=db_,
            var=round(da - db_, 2) if da is not None and db_ is not None else None,
            meta_ok=None if da is None else da >= cfg.meta, quedas=a["quedas"] if a else 0,
            fora_s=a["fora_s"] if a else 0, fora=fmt_duracao(a["fora_s"]) if a else "",
            ms=a["ms"] if a else None, perda=a["perda"] if a else None))
        if a:
            o = ops.setdefault(f["operadora"] or "(sem operadora)",
                               dict(operadora=f["operadora"] or "(sem operadora)", filiais=0, rod=0, ok=0,
                                    quedas=0, fora_s=0, abaixo=0))
            o["filiais"] += 1
            o["rod"] += a["rod"]
            o["ok"] += a["ok"]
            o["quedas"] += a["quedas"]
            o["fora_s"] += a["fora_s"]
            o["abaixo"] += 1 if da < cfg.meta else 0
    operadoras = []
    for o in sorted(ops.values(), key=lambda x: x["operadora"].lower()):
        o["disp"] = disp(o["rod"], o["ok"])
        o["fora"] = fmt_duracao(o["fora_s"])
        operadoras.append(o)
    medidas = [l for l in linhas if l["disp"] is not None]
    resumo = dict(
        filiais=len(medidas), na_meta=sum(1 for l in medidas if l["meta_ok"]),
        media=round(sum(l["disp"] for l in medidas) / len(medidas), 2) if medidas else None,
        quedas=sum(l["quedas"] for l in medidas), fora=fmt_duracao(sum(l["fora_s"] for l in medidas)))
    sq = quedas_servidor(db, ini.isoformat() + " 00:00:00", fim.isoformat() + " 23:59:59")
    for q in sq:
        q["duracao_s"] = int((datetime.strptime(q["fim"], FMT) - datetime.strptime(q["inicio"], FMT)).total_seconds())
        q["duracao"] = fmt_duracao(q["duracao_s"])
    servidor = dict(quedas=len(sq), fora=fmt_duracao(sum(q["duracao_s"] for q in sq)), lista=sq)
    return dict(mes=mes, mes_ant=ant, filiais=linhas, operadoras=operadoras, resumo=resumo, servidor=servidor)


def csv_relatorio(rel, meta):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([f"Disponibilidade das filiais - {rel['mes']} (meta {num_br(meta, 1)}%, base: roteador principal)"])
    w.writerow([])
    w.writerow(["Filial", "Operadora", "Disponibilidade %", f"{rel['mes_ant']} %", "Variacao (p.p.)", "Meta",
                "Quedas", "Tempo indisponivel", "Latencia media ms", "Perda media %"])
    for f in rel["filiais"]:
        w.writerow([f["nome"], f["operadora"], num_br(f["disp"], 2), num_br(f["disp_ant"], 2), num_br(f["var"], 2),
                    "" if f["meta_ok"] is None else ("atingida" if f["meta_ok"] else "ABAIXO"), f["quedas"],
                    f["fora"], num_br(f["ms"]), num_br(f["perda"], 2)])
    w.writerow([])
    w.writerow(["Operadora", "Filiais", "Disponibilidade %", "Filiais abaixo da meta", "Quedas", "Tempo indisponivel"])
    for o in rel["operadoras"]:
        w.writerow([o["operadora"], o["filiais"], num_br(o["disp"], 2), o["abaixo"], o["quedas"], o["fora"]])
    w.writerow([])
    w.writerow(["Quedas do proprio servidor (nenhuma filial respondia; periodo fora do calculo das filiais)"])
    w.writerow(["Inicio", "Fim", "Duracao"])
    for q in rel["servidor"]["lista"]:
        w.writerow([q["inicio"], "(em andamento)" if q["aberta"] else q["fim"], q["duracao"]])
    if not rel["servidor"]["lista"]:
        w.writerow(["Nenhuma no mes"])
    return ("﻿" + buf.getvalue()).encode("utf-8")


# ---------------------------------------------------------------- cadastro
def validar_filial(dados, parcial=False):
    f = {k: str(dados.get(k, "")).strip()[:200] for k in CAMPOS_FILIAL if k in dados or not parcial}
    if "nome" in f and not f["nome"]:
        raise ValueError("Informe o nome da filial.")
    f.update(validar_local(dados, parcial))
    return f


def validar_local(dados, parcial=False):
    """CEP (8 digitos ou vazio), endereco em texto e coordenadas (lat/lon ou vazio)."""
    f = {}
    if "cep" in dados or not parcial:
        cep = re.sub(r"\D", "", str(dados.get("cep") or ""))
        if cep and len(cep) != 8:
            raise ValueError("CEP invalido: use 8 numeros (ex. 89250-000).")
        f["cep"] = cep
    if "local" in dados or not parcial:
        f["local"] = str(dados.get("local") or "").strip()[:200]
    for k, lim in (("lat", 90), ("lon", 180)):
        if k in dados or not parcial:
            v = dados.get(k)
            if v in (None, ""):
                f[k] = None
                continue
            try:
                v = float(str(v).replace(",", "."))
            except ValueError:
                raise ValueError("Coordenada invalida: " + str(dados.get(k)))
            if not -lim <= v <= lim:
                raise ValueError("Coordenada fora do mapa: " + str(v))
            f[k] = round(v, 6)
    if ("lat" in f) != ("lon" in f) or (f.get("lat") is None) != (f.get("lon") is None):
        raise ValueError("Informe latitude e longitude juntas.")
    return f


def ler_matriz(db: Banco):
    r = db.q("SELECT valor FROM estado WHERE chave='matriz'")
    try:
        return json.loads(r[0]["valor"]) if r else None
    except ValueError:
        return None


def validar_dispositivo(dados, parcial=False, tipos=None):
    """tipos = {nome minusculo: nome} (mapa_tipos). Com tipos, so aceita tipo da lista (v3.12)."""
    d = {}
    if "endereco" in dados or not parcial:
        d["endereco"] = str(dados.get("endereco", "")).strip()
        if not RE_ENDERECO.match(d["endereco"]):
            raise ValueError(f"Endereco invalido: '{d['endereco']}'. Use IP (10.0.0.1) ou nome (impressora.local).")
    if "tipo" in dados or not parcial:
        tp = " ".join(str(dados.get("tipo", "")).split())[:60] or "Outro"
        if tipos is not None:
            if tp.lower() not in tipos:
                raise ValueError(f"Tipo '{tp}' nao esta na lista de tipos (Cadastro > Tipos de dispositivo).")
            tp = tipos[tp.lower()]
        d["tipo"] = tp
    if "nome" in dados or not parcial:
        d["nome"] = str(dados.get("nome", "")).strip()[:120]
    for k in ("principal", "alarme"):
        if k in dados or not parcial:
            d[k] = 1 if dados.get(k) in (True, 1, "1", "sim", "true", "on") else 0
    return d


def gravar_dispositivo(db: Banco, fid: int, d: dict, hid: int = None):
    """Insere ou altera. So um roteador principal por filial."""
    with db.lock:
        try:
            db.con.execute("BEGIN")
            if d.get("principal"):
                db.con.execute("UPDATE hosts SET principal=0 WHERE filial_id=? AND id<>?", (fid, hid or -1))
            if hid:
                db.con.execute(f"UPDATE hosts SET {', '.join(k + '=?' for k in d)} WHERE id=?", (*d.values(), hid))
            else:
                cur = db.con.execute(f"INSERT INTO hosts ({','.join(d)}, filial_id, criado_em) VALUES "
                                     f"({','.join('?' * len(d))}, ?, ?)", (*d.values(), fid, agora()))
                hid = cur.lastrowid
            db.con.execute("COMMIT")
        except Exception:
            db.con.execute("ROLLBACK")
            raise
    return hid


def ler_lote(texto: str, tipos=None):
    """Linhas 'IP;tipo;nome' (tambem aceita TAB ou virgula). '#' = comentario."""
    itens, erros = [], []
    for n, linha in enumerate(texto.splitlines(), 1):
        linha = linha.strip()
        if not linha or linha.startswith("#"):
            continue
        sep = ";" if ";" in linha else ("\t" if "\t" in linha else ",")
        partes = [p.strip() for p in linha.split(sep)]
        try:
            d = validar_dispositivo({"endereco": partes[0], "tipo": partes[1] if len(partes) > 1 else "",
                                     "nome": sep.join(partes[2:]) if len(partes) > 2 else ""}, tipos=tipos)
            itens.append((n, d))
        except ValueError as ex:
            erros.append(dict(linha=n, erro=str(ex)))
    return itens, erros


# ---------------------------------------------------------------- web
class App:
    def __init__(self, cfg, db, monitor):
        self.cfg, self.db, self.monitor = cfg, db, monitor
        self.servidor = None
        self.impressao = None  # SHA-256 do certificado HTTPS dos agentes


def criar_handler(app: App):
    pagina = PASTA_PROGRAMA / "painel.html"
    exige_senha = bool(app.cfg.web_usuario or app.cfg.web_senha)
    esperado = base64.b64encode(f"{app.cfg.web_usuario}:{app.cfg.web_senha}".encode()).decode()

    class H(BaseHTTPRequestHandler):
        server_version = f"MonitorFiliais/{VERSAO}"

        def log_message(self, fmt, *args):
            log.debug("web: " + fmt, *args)

        def _resp(self, codigo, corpo: bytes, tipo="application/json; charset=utf-8", extra=None):
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(corpo)

        def _json(self, obj, codigo=200):
            self._resp(codigo, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _autorizado(self):
            if not exige_senha:
                return True
            a = self.headers.get("Authorization", "")
            if a.startswith("Basic ") and hmac.compare_digest(a[6:].strip(), esperado):
                return True
            self._resp(401, b'{"erro":"senha"}', extra={"WWW-Authenticate": 'Basic realm="Monitor de Filiais"'})
            return False

        def _corpo(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(min(n, 1_000_000)).decode("utf-8")) if n else {}

        @staticmethod
        def _id(s):
            return int(s) if s.isdigit() else -1

        def do_GET(self):
            if not self._autorizado():
                return
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            p = [x for x in u.path.split("/") if x]
            if u.path == "/":
                return self._resp(200, pagina.read_bytes(), "text/html; charset=utf-8")
            if p == ["api", "status"]:
                return self._json(dados_status(app.db, app.monitor))
            if p == ["api", "geral"]:
                d = dados_geral(app.db, app.cfg, ler_mes(qs))
                d.update(versao=VERSAO, meta=app.cfg.meta, intervalo=app.cfg.intervalo,
                         pings_por_rodada=app.cfg.pings_por_rodada, falhas_para_alerta=app.cfg.falhas_para_alerta,
                         dias_historico=app.cfg.dias_historico, ultima_rodada=app.monitor.ultima_rodada,
                         duracao_rodada=app.monitor.duracao_rodada, matriz=ler_matriz(app.db))
                try:
                    d["saude"] = dados_saude(app.db, app.cfg)["resumo"]
                except Exception:
                    log.exception("Erro no resumo da saude dos PCs")
                return self._json(d)
            if len(p) == 3 and p[:2] == ["api", "filial"]:
                d = dados_filial(app.db, self._id(p[2]), ler_mes(qs))
                if d is None:
                    return self._json({"erro": "filial nao encontrada"}, 404)
                d.update(meta=app.cfg.meta, intervalo=app.cfg.intervalo)
                return self._json(d)
            if len(p) == 3 and p[:2] == ["api", "serie"]:
                d = dados_serie(app.db, app.cfg, self._id(p[2]), qs)
                if d is None:
                    return self._json({"erro": "dispositivo nao encontrado"}, 404)
                return self._json(d)
            if p == ["api", "relatorio"]:
                d = dados_relatorio(app.db, app.cfg, ler_mes(qs))
                d["meta"] = app.cfg.meta
                return self._json(d)
            if p == ["api", "inventario"]:
                d = dados_inventario(app.db, qs)
                d["agente"] = dict(porta=app.cfg.porta_agente, ativo=bool(app.impressao), impressao=app.impressao,
                                   endereco=endereco_para_agentes(app.cfg, self.headers.get("Host")),
                                   intervalo_pcs_min=round(app.cfg.intervalo_pcs / 60, 1),
                                   versao_publicada=versao_publicada(), atualizar=app.cfg.atualizar_agentes)
                return self._json(d)
            if p == ["api", "saude"]:
                return self._json(dados_saude(app.db, app.cfg))
            if p == ["api", "programas", "catalogo"]:  # v3.11.1: /api/programas?q= e o "Procurar programa"
                return self._json(dados_programas(app.db))
            if p == ["api", "programas", "excecoes"]:   # v3.13
                return self._json(dados_excecoes(app.db))
            if len(p) == 4 and p[:3] == ["api", "programas", "ficha"]:   # v3.13
                d = ficha_programa(app.db, self._id(p[3]))
                if d:
                    d["reinicio_liberado"] = exige_senha   # v3.14: desinstalar pelo painel tambem exige senha
                return self._json(d) if d else self._json({"erro": "Programa nao encontrado no catalogo"}, 404)
            if p == ["api", "servicos"]:
                d = dados_servicos(app.db)
                d["reinicio_liberado"] = exige_senha
                return self._json(d)
            if len(p) == 3 and p[:2] == ["api", "saude"]:
                d = dados_saude_pc(app.db, app.cfg, self._id(p[2]), qs)
                if d is not None:
                    d["reinicio_liberado"] = exige_senha
                if d is None:
                    return self._json({"erro": "PC nao encontrado"}, 404)
                return self._json(d)
            if p == ["api", "programas"]:
                return self._json(buscar_programas(app.db, (qs.get("q") or [""])[0]))
            if p == ["api", "auditoria"]:
                return self._json(dados_auditoria(app.db, qs))
            if p == ["api", "tipos"]:   # v3.12
                return self._json({"itens": tipos_dispositivo(app.db)})
            if p == ["api", "equipamentos"]:   # v3.12: inventario geral
                return self._json(dados_equipamentos(app.db))
            if u.path == "/equipamentos.csv":
                itens = filtrar_equipamentos(dados_equipamentos(app.db)["itens"], qs)
                return self._resp(200, csv_equipamentos(itens), "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="inventario_geral_{date.today()}.csv"'})
            if u.path == "/auditoria.csv":
                return self._resp(200, csv_auditoria(dados_auditoria(app.db, qs)), "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="auditoria_pcs_{date.today()}.csv"'})
            if u.path == "/saude_pcs.csv":
                return self._resp(200, csv_saude(dados_saude(app.db, app.cfg)), "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="saude_pcs_{date.today()}.csv"'})
            if u.path == "/programas.csv":
                iid = (qs.get("id") or [""])[0]
                return self._resp(200, csv_programas(app.db, int(iid) if iid.isdigit() else None),
                                  "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="programas_{iid or "todos"}_{date.today()}.csv"'})
            if u.path == "/inventario.csv":
                return self._resp(200, csv_inventario(dados_inventario(app.db, {})), "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="inventario_pcs_{date.today()}.csv"'})
            if len(p) == 2 and p[0] == "agente" and p[1] in ("instalar_agente.bat", "desinstalar_agente.bat"):
                if p[1].startswith("instalar") and not app.impressao:
                    return self._json({"erro": "porta dos agentes desligada ou com erro (veja monitor.log)"}, 503)
                corpo = gerar_agente(app, self.headers.get("Host"), p[1].split("_")[0])
                return self._resp(200, corpo, "application/octet-stream",
                                  {"Content-Disposition": f'attachment; filename="{p[1]}"'})
            if u.path == "/relatorio.csv":
                mes = ler_mes(qs)
                return self._resp(200, csv_relatorio(dados_relatorio(app.db, app.cfg, mes), app.cfg.meta),
                                  "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="disponibilidade_filiais_{mes}.csv"'})
            self._json({"erro": "nao encontrado"}, 404)

        def do_POST(self):
            if not self._autorizado():
                return
            p = [x for x in urlparse(self.path).path.split("/") if x]
            try:
                dados = self._corpo()
            except (ValueError, UnicodeDecodeError):
                return self._json({"erro": "JSON invalido"}, 400)
            try:
                # filiais
                if p == ["api", "filiais"]:
                    f = validar_filial(dados)
                    ip = str(dados.get("ip_principal", "")).strip()
                    disp_p = validar_dispositivo({"endereco": ip, "tipo": TIPO_PRINCIPAL, "principal": 1,
                                                  "alarme": 1}) if ip else None
                    if disp_p and app.db.q("SELECT 1 FROM hosts WHERE endereco=?", (ip,)):
                        return self._json({"erro": f"{ip} ja esta cadastrado."}, 409)
                    fid = app.db.x(f"INSERT INTO filiais ({','.join(f)}, criado_em) VALUES "
                                   f"({','.join('?' * len(f))}, ?)", (*f.values(), agora()))
                    if disp_p:
                        gravar_dispositivo(app.db, fid, disp_p)
                        app.monitor.acordar.set()
                    log.info("Filial cadastrada: %s", f["nome"])
                    return self._json({"id": fid})
                if len(p) == 3 and p[:2] == ["api", "filiais"]:
                    fid = self._id(p[2])
                    if not app.db.q("SELECT 1 FROM filiais WHERE id=?", (fid,)):
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    f = validar_filial(dados, parcial=True)
                    if f:
                        app.db.x(f"UPDATE filiais SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), fid))
                    return self._json({"ok": True})
                # inventario
                if p == ["api", "gateways"]:
                    gw, fid = _ipv4(dados.get("gateway")), int(dados.get("filial_id") or 0)
                    if not gw:
                        return self._json({"erro": "Gateway invalido."}, 400)
                    if not app.db.q("SELECT 1 FROM filiais WHERE id=?", (fid,)):
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    return self._json({"ok": True, "pcs": vincular_gateway(app.db, gw, fid)})
                if p == ["api", "inventario", "chave"]:
                    chave_agente(app.db, nova=True)
                    return self._json({"ok": True})
                if p == ["api", "servicos"]:   # incluir na lista (inv_id 0 ou ausente = todos os PCs)
                    nome = nome_servico(dados.get("nome"))
                    iid = int(dados.get("inv_id") or 0)
                    if iid and not app.db.q("SELECT 1 FROM inventario WHERE id=?", (iid,)):
                        return self._json({"erro": "PC nao encontrado"}, 404)
                    if app.db.q("SELECT 1 FROM servicos_lista WHERE nome=? AND inv_id IN (0, ?)", (nome, iid)):
                        return self._json({"erro": f"{nome} ja esta na lista" + ("" if iid else " de todos os PCs")
                                           + "."}, 409)
                    if not iid:   # passou a valer para todos: tira as copias por PC
                        app.db.x("DELETE FROM servicos_lista WHERE nome=? AND inv_id<>0", (nome,))
                    app.db.x("INSERT INTO servicos_lista (inv_id, nome, criado_em) VALUES (?,?,?)", (iid, nome, agora()))
                    log.info("Servicos: %s incluido na lista (%s)", nome, f"PC {iid}" if iid else "todos os PCs")
                    return self._json({"ok": True})
                if p == ["api", "tipos"]:   # v3.12: adicionar tipo na lista
                    return self._json({"nome": adicionar_tipo(app.db, dados.get("nome"))})
                if p == ["api", "tipos", "excluir"]:
                    try:
                        return self._json({"nome": excluir_tipo(app.db, dados.get("nome"))})
                    except LookupError as ex:
                        return self._json({"erro": str(ex)}, 404)
                if p == ["api", "programas", "permitir"]:   # catalogo: vale para todos os PCs
                    if "situacao" in dados:   # v3.13: "permitido", "negado" ou "aguardando"
                        sit = dados.get("situacao")
                        if sit not in ("permitido", "negado", "aguardando"):
                            raise ValueError("Situacao invalida: use permitido, negado ou aguardando.")
                        valor = None if sit == "aguardando" else sit == "permitido"
                    else:
                        valor = bool(dados.get("permitido"))
                    n = permitir_programas(app.db, dados.get("ids"), valor)
                    return self._json({"ok": True, "alterados": n})
                if p == ["api", "programas", "setor"]:   # v3.13: excecao de um setor
                    try:
                        permitir_setor(app.db, dados.get("setor"), int(dados.get("programa_id") or 0),
                                       valor_excecao(dados.get("excecao")))
                    except LookupError as ex:
                        return self._json({"erro": str(ex)}, 404)
                    return self._json({"ok": True})
                if p == ["api", "programas", "pc"]:   # excecao de um PC
                    if "excecao" in dados:   # v3.13: "permitido", "negado" ou "" (tira a excecao)
                        valor = valor_excecao(dados.get("excecao"))
                    else:   # painel da v3.12: permitido true = permitir so neste PC, false = tirar a excecao
                        valor = True if dados.get("permitido") else None
                    try:
                        permitir_no_pc(app.db, int(dados.get("inv_id") or 0), int(dados.get("programa_id") or 0),
                                       valor)
                    except LookupError as ex:
                        return self._json({"erro": str(ex)}, 404)
                    return self._json({"ok": True})
                if p == ["api", "servicos", "remover"]:
                    nome, iid = str(dados.get("nome") or ""), int(dados.get("inv_id") or 0)
                    app.db.x("DELETE FROM servicos_lista WHERE nome=? AND inv_id=?", (nome, iid))
                    log.info("Servicos: %s retirado da lista (%s)", nome, f"PC {iid}" if iid else "todos os PCs")
                    return self._json({"ok": True})
                if len(p) == 4 and p[:2] == ["api", "inventario"] and p[3] == "reiniciar":
                    if not exige_senha:
                        return self._json({"erro": "O reinicio remoto so funciona com usuario e senha no painel "
                                                   "([web] usuario e senha no config.ini do servidor)."}, 403)
                    try:
                        cid = pedir_reinicio(app.db, self._id(p[2]), dados.get("servico"), app.cfg.web_usuario,
                                             self.client_address[0])
                    except LookupError as ex:
                        return self._json({"erro": str(ex)}, 404)
                    return self._json({"ok": True, "id": cid})
                if len(p) == 4 and p[:2] == ["api", "inventario"] and p[3] in ("renomear", "reiniciar_pc",
                                                                                 "cancelar_pedido"):
                    # v3.16: so com usuario e senha no painel (fica registrado quem pediu)
                    if not exige_senha:
                        return self._json({"erro": "Renomear e reiniciar o PC pelo painel so funcionam com usuario e "
                                                   "senha no painel ([web] usuario e senha no config.ini)."}, 403)
                    try:
                        if p[3] == "renomear":
                            cid = pedir_renomear(app.db, self._id(p[2]), dados.get("nome"), app.cfg.web_usuario,
                                                 self.client_address[0])
                        elif p[3] == "reiniciar_pc":
                            cid = pedir_reinicio_pc(app.db, self._id(p[2]), dados.get("quando"), app.cfg.web_usuario,
                                                    self.client_address[0])
                        else:
                            cid = int(dados.get("id") or 0)
                            cancelar_pedido(app.db, self._id(p[2]), cid, app.cfg.web_usuario, self.client_address[0])
                    except LookupError as ex:
                        return self._json({"erro": str(ex)}, 404)
                    return self._json({"ok": True, "id": cid})
                if len(p) == 4 and p[:2] == ["api", "inventario"] and p[3] == "desinstalar_programa":
                    # v3.14: so com usuario e senha no painel (fica registrado quem pediu), igual ao reinicio
                    if not exige_senha:
                        return self._json({"erro": "Desinstalar pelo painel so funciona com usuario e senha no painel "
                                                   "([web] usuario e senha no config.ini do servidor)."}, 403)
                    try:
                        cid = pedir_desinstalacao(app.db, self._id(p[2]), dados.get("nome"), dados.get("versao"),
                                                  app.cfg.web_usuario, self.client_address[0])
                    except LookupError as ex:
                        return self._json({"erro": str(ex)}, 404)
                    return self._json({"ok": True, "id": cid})
                if len(p) == 4 and p[:2] == ["api", "inventario"] and p[3] == "nome":
                    # v3.12: o nome do usuario vem do programa de Chamados (ele grava inventario.nome_usuario
                    # direto no monitor.db); o Monitor nao altera mais esse campo.
                    return self._json({"erro": "O nome do usuario vem do programa de Chamados (ficha do "
                                               "equipamento); o Monitor nao altera."}, 403)
                if len(p) == 4 and p[:2] == ["api", "inventario"] and p[3] == "desinstalar":
                    r = app.db.q("SELECT instalacao, hostname FROM inventario WHERE id=?", (self._id(p[2]),))
                    if not r:
                        return self._json({"erro": "PC nao encontrado"}, 404)
                    cancelar = bool(dados.get("cancelar"))
                    app.db.x("UPDATE inventario SET desinstalar=? WHERE id=?",
                             ("" if cancelar else r[0]["instalacao"] or "?", self._id(p[2])))
                    log.info("Inventario: desinstalacao do agente de %s %s", r[0]["hostname"],
                             "cancelada" if cancelar else "pedida")
                    return self._json({"ok": True})
                # localizacao da matriz (centro do mapa)
                if p == ["api", "matriz"]:
                    m = validar_local(dados)
                    m["nome"] = str(dados.get("nome") or "Matriz").strip()[:80] or "Matriz"
                    app.db.x("INSERT OR REPLACE INTO estado (chave, valor) VALUES ('matriz', ?)", (json.dumps(m),))
                    return self._json({"ok": True})
                # dispositivos
                if p == ["api", "dispositivos"]:
                    fid = int(dados.get("filial_id") or 0)
                    if not app.db.q("SELECT 1 FROM filiais WHERE id=?", (fid,)):
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    d = validar_dispositivo(dados, tipos=mapa_tipos(app.db))
                    try:
                        hid = gravar_dispositivo(app.db, fid, d)
                    except sqlite3.IntegrityError:
                        return self._json({"erro": f"{d['endereco']} ja esta cadastrado."}, 409)
                    log.info("Dispositivo cadastrado: %s %s (%s)", d["tipo"], d["nome"], d["endereco"])
                    app.monitor.acordar.set()
                    return self._json({"id": hid})
                if p == ["api", "dispositivos", "lote"]:
                    fid = int(dados.get("filial_id") or 0)
                    if not app.db.q("SELECT 1 FROM filiais WHERE id=?", (fid,)):
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    itens, erros = ler_lote(str(dados.get("texto", "")), mapa_tipos(app.db))
                    tem_principal = bool(app.db.q("SELECT 1 FROM hosts WHERE filial_id=? AND principal=1", (fid,)))
                    criados = 0
                    for n, d in itens:
                        if d["tipo"].lower() == TIPO_PRINCIPAL.lower() and not tem_principal:
                            d["principal"] = d["alarme"] = 1
                            tem_principal = True
                        try:
                            gravar_dispositivo(app.db, fid, d)
                            criados += 1
                        except sqlite3.IntegrityError:
                            erros.append(dict(linha=n, erro=f"{d['endereco']} ja esta cadastrado."))
                    log.info("Lote: %d dispositivo(s) cadastrado(s), %d erro(s)", criados, len(erros))
                    if criados:
                        app.monitor.acordar.set()
                    return self._json({"criados": criados, "erros": sorted(erros, key=lambda e: e["linha"])})
                if len(p) == 3 and p[:2] == ["api", "dispositivos"]:
                    hid = self._id(p[2])
                    h = app.db.q("SELECT filial_id FROM hosts WHERE id=?", (hid,))
                    if not h:
                        return self._json({"erro": "dispositivo nao encontrado"}, 404)
                    d = validar_dispositivo(dados, parcial=True, tipos=mapa_tipos(app.db))
                    if d:
                        try:
                            gravar_dispositivo(app.db, h[0]["filial_id"], d, hid)
                        except sqlite3.IntegrityError:
                            return self._json({"erro": f"{d.get('endereco')} ja esta cadastrado."}, 409)
                    return self._json({"ok": True})
                if len(p) == 4 and p[:2] == ["api", "dispositivos"] and p[3] == "pausar":
                    hid = self._id(p[2])
                    h = app.db.q("SELECT * FROM hosts WHERE id=?", (hid,))
                    if not h:
                        return self._json({"erro": "dispositivo nao encontrado"}, 404)
                    novo = 0 if h[0]["ativo"] else 1
                    app.db.x("UPDATE hosts SET ativo=?, status='NOVO', falhas=0, primeira_falha=NULL WHERE id=?",
                             (novo, hid))
                    log.info("%s: %s", "Reativado" if novo else "Pausado", h[0]["endereco"])
                    if novo:
                        app.monitor.acordar.set()
                    return self._json({"ok": True})
            except ValueError as ex:
                return self._json({"erro": str(ex)}, 400)
            if p == ["api", "encerrar"]:
                self._json({"ok": True})
                log.info("Encerrado pelo painel")
                threading.Thread(target=app.servidor.shutdown, daemon=True).start()
                return
            self._json({"erro": "nao encontrado"}, 404)

        def do_DELETE(self):
            if not self._autorizado():
                return
            p = [x for x in urlparse(self.path).path.split("/") if x]
            if len(p) == 3 and p[:2] in (["api", "dispositivos"], ["api", "filiais"]) and p[2].isdigit():
                i = int(p[2])
                if p[1] == "filiais":
                    hids = [r["id"] for r in app.db.q("SELECT id FROM hosts WHERE filial_id=?", (i,))]
                    nome = app.db.q("SELECT nome FROM filiais WHERE id=?", (i,))
                    app.db.x("DELETE FROM filiais WHERE id=?", (i,))
                    log.info("Filial removida: %s (%d dispositivos)", nome[0]["nome"] if nome else i, len(hids))
                    app.db.x("DELETE FROM gateways WHERE filial_id=?", (i,))
                else:
                    hids = [i]
                for hid in hids:
                    remover_host(app.db, hid)
                return self._json({"ok": True})
            if len(p) == 3 and p[:2] == ["api", "inventario"] and p[2].isdigit():
                # v3.5: o PC sai tambem da filial (dispositivo + historico de ping), menos se for o roteador principal
                inv = app.db.q("SELECT i.hostname, i.host_id, h.principal FROM inventario i "
                               "LEFT JOIN hosts h ON h.id=i.host_id WHERE i.id=?", (int(p[2]),))
                for t in TABELAS_PC:
                    app.db.x(f"DELETE FROM {t} WHERE inv_id=?", (int(p[2]),))
                app.db.x("DELETE FROM inventario WHERE id=?", (int(p[2]),))
                saiu = False
                if inv and inv[0]["host_id"] and not inv[0]["principal"]:
                    remover_host(app.db, inv[0]["host_id"])
                    saiu = True
                if inv:
                    log.info("Inventario removido: %s%s", inv[0]["hostname"],
                             " (e o dispositivo da filial)" if saiu else "")
                return self._json({"ok": True, "dispositivo_removido": saiu})
            if len(p) == 3 and p[:2] == ["api", "gateways"]:
                app.db.x("DELETE FROM gateways WHERE gateway=?", (p[2],))
                return self._json({"ok": True})
            self._json({"erro": "nao encontrado"}, 404)

    return H


# ---------------------------------------------------------------- certificado HTTPS dos agentes
# O Python padrao nao gera certificado; isto cria um auto-assinado (RSA 2048, SHA-256) so com a
# biblioteca padrao. Os agentes nao confiam em autoridade nenhuma: conferem a impressao digital
# (SHA-256) deste certificado, que vai dentro do instalador.
_PRIMOS_PEQ = [p for p in range(3, 2000, 2) if all(p % q for q in range(3, int(p ** .5) + 1, 2))]


def _provavel_primo(n, rodadas=40):
    if any(n % p == 0 for p in _PRIMOS_PEQ):
        return n in _PRIMOS_PEQ
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for _ in range(rodadas):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _primo(bits):
    while True:
        n = secrets.randbits(bits) | (3 << (bits - 2)) | 1
        if _provavel_primo(n):
            return n


def _der(tag, v: bytes):
    n = len(v)
    if n < 128:
        return bytes([tag, n]) + v
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(b)]) + b + v


def _int(x):
    return _der(0x02, x.to_bytes(x.bit_length() // 8 + 1, "big"))


def _seq(*partes):
    return _der(0x30, b"".join(partes))


def _oid(s):
    n = [int(x) for x in s.split(".")]
    out = bytes([40 * n[0] + n[1]])
    for v in n[2:]:
        grupo = [v & 0x7F]
        v >>= 7
        while v:
            grupo.append(0x80 | (v & 0x7F))
            v >>= 7
        out += bytes(reversed(grupo))
    return _der(0x06, out)


def _tempo(d: datetime):
    if d.year < 2050:
        return _der(0x17, d.strftime("%y%m%d%H%M%SZ").encode())
    return _der(0x18, d.strftime("%Y%m%d%H%M%SZ").encode())


def _pem(rotulo, der):
    b = base64.b64encode(der).decode()
    return (f"-----BEGIN {rotulo}-----\n" + "\n".join(b[i:i + 64] for i in range(0, len(b), 64))
            + f"\n-----END {rotulo}-----\n")


def gerar_certificado(arq_cert: Path, arq_chave: Path, nomes=()):
    """Cria chave RSA 2048 + certificado auto-assinado valido por 20 anos. Devolve a impressao SHA-256."""
    e = 65537
    while True:
        p, q = _primo(1024), _primo(1024)
        fi = (p - 1) * (q - 1)
        if p != q and fi % e:
            break
    n, d = p * q, pow(e, -1, fi)
    chave = _seq(_int(0), _int(n), _int(e), _int(d), _int(p), _int(q), _int(d % (p - 1)), _int(d % (q - 1)),
                 _int(pow(q, -1, p)))
    sha256rsa = _seq(_oid("1.2.840.113549.1.1.11"), b"\x05\x00")
    nome = _seq(_der(0x31, _seq(_oid("2.5.4.3"), _der(0x0C, "Monitor de Filiais - agentes".encode()))))
    agora_utc = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    validade = _seq(_tempo(agora_utc - timedelta(days=1)), _tempo(agora_utc + timedelta(days=365 * 20)))
    chave_pub = _seq(_seq(_oid("1.2.840.113549.1.1.1"), b"\x05\x00"), _der(0x03, b"\x00" + _seq(_int(n), _int(e))))
    alt = b""
    for x in nomes:
        try:
            alt += _der(0x87, ipaddress.ip_address(x).packed)
        except ValueError:
            if x:
                alt += _der(0x82, x.encode("ascii", "ignore"))
    exts = [_seq(_oid("2.5.29.19"), _der(0x04, _seq()))]  # basicConstraints: nao e autoridade
    if alt:
        exts.append(_seq(_oid("2.5.29.17"), _der(0x04, _der(0x30, alt))))  # subjectAltName
    tbs = _seq(_der(0xA0, _int(2)), _int(secrets.randbits(63) | 1), sha256rsa, nome, validade, nome, chave_pub,
               _der(0xA3, _seq(*exts)))
    k = (n.bit_length() + 7) // 8
    info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(tbs).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(info) - 3) + b"\x00" + info
    assinatura = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    cert = _seq(tbs, sha256rsa, _der(0x03, b"\x00" + assinatura))
    arq_chave.write_text(_pem("RSA PRIVATE KEY", chave), encoding="ascii")
    arq_cert.write_text(_pem("CERTIFICATE", cert), encoding="ascii")
    return hashlib.sha256(cert).hexdigest().upper()


def impressao_certificado(arq_cert: Path):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(arq_cert.read_text(encoding="ascii"))).hexdigest().upper()


# ---------------------------------------------------------------- inventario (agente dos PCs)
# O agente de cada PC manda os dados por HTTPS (porta_agente). O gateway padrao do PC diz a filial:
# tabela gateways (vinculo manual) ou o IP do roteador principal da filial. Gateway desconhecido fica
# em "Gateways sem filial" ate alguem vincular. O PC vira um dispositivo tipo PC (origem='agente'):
# e pingado a cada intervalo_pcs, mas nunca toca alarme, nao gera queda/retorno e nao entra em
# disponibilidade nem nos contadores de "sem ping". So registro.
RE_MAQUINA = re.compile(r"^[A-Za-z0-9:._-]{4,90}$")
# v3.17: UUID de fabrica que se repete em muitas placas-mae (o agente usa o UUID como identidade do PC). Os PCs com
# identificador desta lista, ou com repeticao detectada no envio, sao separados pela instalacao do agente.
UUIDS_GENERICOS = ("UUID:03000200-0400-0500-0006-000700080009",)
CAMPOS_INV_TXT = ("instalacao", "agente_versao", "hostname", "dominio", "usuario", "so", "versao", "build",
                  "arquitetura", "fabricante", "modelo", "serie", "uuid", "cpu", "ip", "mascara", "gateway", "mac",
                  "atualizacao", "anydesk")
CAMPOS_INV_NUM = ("nucleos", "threads", "ram_gb")
TIPO_PC = "PC"


def _ipv4(v):
    try:
        return str(ipaddress.IPv4Address(str(v or "").strip()))
    except ValueError:
        return ""


def validar_inventario(d):
    if not isinstance(d, dict):
        raise ValueError("corpo invalido")
    maq = str(d.get("maquina") or "").strip()
    if not RE_MAQUINA.match(maq):
        raise ValueError("identificador da maquina invalido")
    r = {"maquina": maq}
    for k in CAMPOS_INV_TXT:
        r[k] = str(d.get(k) if d.get(k) is not None else "").strip()[:200]
    for k in CAMPOS_INV_NUM:
        try:
            r[k] = round(float(d.get(k)), 1) if d.get(k) not in (None, "") else None
        except (TypeError, ValueError):
            r[k] = None
    r["ip"], r["gateway"] = _ipv4(r["ip"]), _ipv4(r["gateway"])
    r["mascara"] = _ipv4(r["mascara"])
    r["anydesk"] = r["anydesk"] if re.fullmatch(r"\d{6,12}", r["anydesk"]) else ""  # so o numero do AnyDesk
    dns = d.get("dns") or []
    r["dns"] = [_ipv4(x) or str(x)[:60] for x in (dns if isinstance(dns, list) else [dns])][:8]
    discos = []
    for x in (d.get("discos") or [])[:16] if isinstance(d.get("discos"), list) else []:
        if isinstance(x, dict):
            try:
                gb = round(float(x.get("tamanho_gb") or 0))
            except (TypeError, ValueError):
                gb = 0
            discos.append({"modelo": str(x.get("modelo") or "")[:120], "tamanho_gb": gb,
                           "tipo": str(x.get("tipo") or "")[:20], "interface": str(x.get("interface") or "")[:20]})
    r["discos"] = discos
    return r


def _filial_do_gateway(con, gw):
    if not gw:
        return None
    x = con.execute("SELECT g.filial_id FROM gateways g JOIN filiais f ON f.id=g.filial_id WHERE g.gateway=?",
                    (gw,)).fetchone()
    if x:
        return x[0]
    x = con.execute("SELECT filial_id FROM hosts WHERE principal=1 AND endereco=? AND filial_id IS NOT NULL",
                    (gw,)).fetchone()
    return x[0] if x else None


def _liberar_ip(con, ip, dono_id):
    """O IP esta com outro dispositivo. Se o outro e um PC do agente (o DHCP deu o IP dele para este),
    o outro passa a ser pingado pelo nome e fica marcado 'IP desatualizado'. Cadastro manual nao e mexido."""
    outro = con.execute("SELECT h.id, i.id inv_id, i.hostname FROM hosts h LEFT JOIN inventario i ON i.host_id=h.id "
                        "WHERE h.endereco=? AND h.id<>?", (ip, dono_id or -1)).fetchone()
    if not outro:
        return True
    if outro["inv_id"] is None:
        return False
    novo = (outro["hostname"] or "").lower()
    if novo and RE_ENDERECO.match(novo) and not con.execute("SELECT 1 FROM hosts WHERE endereco=?", (novo,)).fetchone():
        con.execute("UPDATE hosts SET endereco=?, status='NOVO', falhas=0, primeira_falha=NULL WHERE id=?",
                    (novo, outro["id"]))
    else:
        con.execute("UPDATE hosts SET endereco=?, ativo=0 WHERE id=?", (f"sem-ip-{outro['id']}", outro["id"]))
    con.execute("UPDATE inventario SET ip_desatualizado=1 WHERE id=?", (outro["inv_id"],))
    log.info("Inventario: IP %s passou para outro PC; %s ficou com IP desatualizado", ip, outro["hostname"])
    return True


# v3.7: auditoria. (categoria, campo do envio, nome no painel). Programas ficam em pc_apps_eventos.
CAMPOS_AUDITORIA = (
    ("identificacao", "hostname", "Nome do PC"), ("identificacao", "usuario", "Login do Windows"),
    ("identificacao", "dominio", "Dominio"), ("identificacao", "anydesk", "AnyDesk"),
    ("identificacao", "agente_versao", "Versao do agente"),
    ("sistema", "so", "Windows"), ("sistema", "versao", "Versao do Windows"), ("sistema", "build", "Build"),
    ("sistema", "arquitetura", "Arquitetura"),
    ("hardware", "fabricante", "Fabricante"), ("hardware", "modelo", "Modelo"), ("hardware", "serie", "Numero de serie"),
    ("hardware", "cpu", "Processador"), ("hardware", "nucleos", "Nucleos"), ("hardware", "threads", "Threads"),
    ("hardware", "ram_gb", "Memoria RAM"), ("hardware", "discos", "Discos"),
    ("rede", "ip", "IP"), ("rede", "mascara", "Mascara"), ("rede", "gateway", "Gateway"), ("rede", "mac", "MAC"),
    ("rede", "dns", "DNS"))
CATEGORIAS_AUDITORIA = ("identificacao", "sistema", "hardware", "rede", "servicos", "programas")


def _valor_auditoria(campo, v):
    if v is None or v == "" or v == []:
        return ""
    if campo == "ram_gb":
        return num_br(v, 1).replace(",0", "") + " GB"
    if campo == "discos":
        return " + ".join(sorted(f"{d.get('tipo') or 'disco'} {d.get('tamanho_gb')} GB ({d.get('modelo') or '?'})"
                                 for d in v if isinstance(d, dict)))
    if campo == "dns":
        return ", ".join(str(x) for x in v)
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def diferencas_inventario(antes, depois):
    """O que mudou entre o cadastro guardado e o envio novo: [(categoria, campo, antes, depois)].
    Campo que o agente antigo nao mandava nao conta como mudanca: nao existia no cadastro guardado, ou estava
    vazio e passou a vir junto com a troca de versao do agente (ex. AnyDesk ao passar da 1.2 para a 1.3)."""
    r = []
    trocou_agente = antes.get("agente_versao") != depois.get("agente_versao")
    for cat, campo, rotulo in CAMPOS_AUDITORIA:
        if campo not in antes or campo not in depois:
            continue
        a, b = _valor_auditoria(campo, antes[campo]), _valor_auditoria(campo, depois[campo])
        if a == "" and trocou_agente and campo != "agente_versao":
            continue
        if a != b:
            r.append((cat, rotulo, a[:300], b[:300]))
    return r


def _mesmo_pc(inv, d):
    """v3.17: o envio d e do PC gravado em inv? Instalacao diferente sozinha pode ser o mesmo PC reinstalado; outro
    PC e instalacao, nome do computador e processador ou MAC diferentes."""
    if not inv["instalacao"] or not d["instalacao"] or inv["instalacao"] == d["instalacao"]:
        return True
    try:
        a = json.loads(inv["dados"])
    except ValueError:
        a = {}
    up = lambda v: str(v or "").strip().upper()
    if up(inv["hostname"]) == up(d["hostname"]):
        return True
    return not any(up(a.get(k)) and up(d.get(k)) and up(a.get(k)) != up(d.get(k)) for k in ("cpu", "mac"))


def receber_inventario(db, d, ip_origem, reprocessar=False):
    """Grava o que o agente mandou. Devolve a resposta para o agente."""
    ts = agora()
    dados_json = json.dumps(d, sort_keys=True, ensure_ascii=False)
    with db.lock:
        con = db.con
        try:
            con.execute("BEGIN")
            # v3.17: identificador repetido (UUID de fabrica): a chave do PC e identificador#instalacao do agente
            maq = chave = d["maquina"]
            if d["instalacao"] and con.execute("SELECT 1 FROM maquinas_repetidas WHERE maquina=?", (maq,)).fetchone():
                chave = maq + "#" + d["instalacao"]
            inv = con.execute("SELECT * FROM inventario WHERE maquina=?", (chave,)).fetchone()
            if chave != maq and inv is None:
                # registro de antes da separacao: fica com o PC da instalacao gravada nele; o outro ganha um novo
                ant = con.execute("SELECT * FROM inventario WHERE maquina=?", (maq,)).fetchone()
                if ant is not None and ant["instalacao"] == d["instalacao"]:
                    con.execute("UPDATE inventario SET maquina=? WHERE id=?", (chave, ant["id"]))
                    inv = con.execute("SELECT * FROM inventario WHERE id=?", (ant["id"],)).fetchone()
                    log.info("Inventario: %s (%s) separado pela instalacao do agente", d["hostname"], maq)
            elif inv is not None and chave == maq and not reprocessar and not _mesmo_pc(inv, d):
                con.execute("INSERT OR IGNORE INTO maquinas_repetidas VALUES (?,?,'detectado')", (maq, ts))
                con.execute("UPDATE inventario SET maquina=? WHERE id=?", (maq + "#" + inv["instalacao"], inv["id"]))
                log.warning("Inventario: identificador %s repetido em dois PCs (%s e %s): separados pela instalacao "
                            "do agente", maq, inv["hostname"], d["hostname"])
                chave = maq + "#" + d["instalacao"]
                inv = con.execute("SELECT * FROM inventario WHERE maquina=?", (chave,)).fetchone()
            host = None
            if inv and inv["host_id"]:
                host = con.execute("SELECT * FROM hosts WHERE id=?", (inv["host_id"],)).fetchone()
            fid = _filial_do_gateway(con, d["gateway"])
            ip, nome_pc = d["ip"], d["hostname"] or d["ip"]
            if host is None and fid is not None and ip:
                h = con.execute("SELECT h.*, (SELECT COUNT(*) FROM inventario i WHERE i.host_id=h.id) n "
                                "FROM hosts h WHERE h.endereco=?", (ip,)).fetchone()
                if h is not None and not h["n"] and h["filial_id"] is not None:
                    host = h  # ja estava cadastrado a mao com esse IP: o agente assume (mantem nome, tipo e historico)
                    log.info("Inventario: %s assumiu o dispositivo ja cadastrado %s", nome_pc, ip)
                else:
                    if h is not None:
                        _liberar_ip(con, ip, None)
                    cur = con.execute("INSERT INTO hosts (endereco, nome, tipo, filial_id, principal, alarme, origem, "
                                      "criado_em) VALUES (?,?,?,?,0,0,'agente',?)", (ip, nome_pc[:120], TIPO_PC, fid, ts))
                    host = con.execute("SELECT * FROM hosts WHERE id=?", (cur.lastrowid,)).fetchone()
                    log.info("Inventario: PC novo %s (%s) na filial %s", nome_pc, ip, fid)
            elif host is not None:
                mud = {}
                if ip and host["endereco"] != ip:
                    if _liberar_ip(con, ip, host["id"]):
                        mud.update(endereco=ip, status="NOVO", falhas=0, primeira_falha=None)
                    else:
                        log.warning("Inventario: %s mudou para %s, mas esse IP esta cadastrado a mao em outro "
                                    "dispositivo; mantido %s", nome_pc, ip, host["endereco"])
                if fid is not None and fid != host["filial_id"] and not host["principal"]:
                    mud["filial_id"] = fid
                if (host["origem"] == "agente" and inv and d["hostname"] and host["nome"] == inv["hostname"]
                        and d["hostname"] != inv["hostname"]):
                    mud["nome"] = d["hostname"][:120]
                if mud:
                    con.execute(f"UPDATE hosts SET {', '.join(k + '=?' for k in mud)} WHERE id=?",
                                (*mud.values(), host["id"]))
                    host = con.execute("SELECT * FROM hosts WHERE id=?", (host["id"],)).fetchone()
            ip_desat = int(bool(host is not None and ip and host["endereco"] != ip))
            hid = host["id"] if host is not None else None
            if inv:
                mudou = inv["dados"] != dados_json
                if mudou and not reprocessar:
                    for cat, campo, antes, depois in diferencas_inventario(json.loads(inv["dados"]), d):
                        con.execute("INSERT INTO pc_auditoria (inv_id, ts, categoria, campo, antes, depois) "
                                    "VALUES (?,?,?,?,?,?)", (inv["id"], ts, cat, campo, antes, depois))
                con.execute("UPDATE inventario SET host_id=?, dados=?, hostname=?, usuario=?, ip=?, gateway=?, "
                            "instalacao=?, ip_desatualizado=?, ultima_mudanca=?, ultimo_envio=?, origem_ip=? WHERE id=?",
                            (hid, dados_json, d["hostname"], d["usuario"], ip, d["gateway"], d["instalacao"], ip_desat,
                             ts if mudou else inv["ultima_mudanca"], inv["ultimo_envio"] if reprocessar else ts,
                             inv["origem_ip"] if reprocessar else ip_origem, inv["id"]))
                inv_id = inv["id"]
            else:
                cur = con.execute("INSERT INTO inventario (maquina, host_id, dados, hostname, usuario, ip, gateway, "
                                  "instalacao, ip_desatualizado, primeiro_envio, ultima_mudanca, ultimo_envio, origem_ip) "
                                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                  (chave, hid, dados_json, d["hostname"], d["usuario"], ip, d["gateway"],
                                   d["instalacao"], ip_desat, ts, ts, ts, ip_origem))
                inv_id = cur.lastrowid
            desinst = inv is not None and inv["desinstalar"] and inv["desinstalar"] == d["instalacao"]
            filial = con.execute("SELECT nome FROM filiais WHERE id=?", (fid,)).fetchone() if fid else None
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    if desinst and not reprocessar:
        log.info("Inventario: pedido de desinstalacao entregue ao agente de %s", d["hostname"])
    return {"ok": True, "id": inv_id, "filial": filial[0] if filial else None,
            "gateway_conhecido": fid is not None, "acao": "desinstalar" if desinst else None}


def remover_host(db, hid):
    """Apaga o dispositivo e o historico de ping dele (pings, eventos, diario). Inventario ligado fica sem host."""
    for t in ("pings", "eventos", "diario"):
        db.x(f"DELETE FROM {t} WHERE host_id=?", (hid,))
    db.x("UPDATE inventario SET host_id=NULL WHERE host_id=?", (hid,))
    db.x("DELETE FROM hosts WHERE id=?", (hid,))


def vincular_gateway(db, gw, fid):
    db.x("INSERT OR REPLACE INTO gateways (gateway, filial_id) VALUES (?,?)", (gw, fid))
    n = 0
    for r in db.q("SELECT dados, origem_ip FROM inventario WHERE gateway=?", (gw,)):
        try:
            receber_inventario(db, json.loads(r["dados"]), r["origem_ip"], reprocessar=True)
            n += 1
        except Exception:
            log.exception("Inventario: erro ao reprocessar PC do gateway %s", gw)
    log.info("Gateway %s vinculado a filial %s (%d PC(s))", gw, fid, n)
    return n


# ---------------------------------------------------------------- nome do usuario (v3.9; desde a v3.12 gravado pelo Chamados TI)
SEM_NOME = "Sem nome (pendente)"


def nome_usuario_txt(r):
    return (r.get("nome_usuario") or "").strip() or SEM_NOME


def dados_inventario(db, qs):
    filtro, args = [], []
    for k, col in (("host_id", "i.host_id"), ("filial_id", "h.filial_id")):
        v = (qs.get(k) or [""])[0]
        if v.isdigit():
            filtro.append(col + "=?")
            args.append(int(v))
    sql = ("SELECT i.*, h.filial_id, h.status, h.ativo, h.endereco, h.ultimo_ms, h.origem, f.nome filial "
           "FROM inventario i LEFT JOIN hosts h ON h.id=i.host_id LEFT JOIN filiais f ON f.id=h.filial_id "
           + ("WHERE " + " AND ".join(filtro) if filtro else "") + " ORDER BY i.hostname COLLATE NOCASE")
    itens = []
    for r in db.q(sql, args):
        r["dados"] = json.loads(r["dados"])
        r.pop("mon", None)
        r["status"] = (status_pc(r["status"], r["ultimo_envio"]) if r["ativo"] else "PAUSADO") if r["host_id"] else None
        r["desinstalar"] = bool(r["desinstalar"])
        itens.append(r)
    vinc = db.q("SELECT g.gateway, g.filial_id, f.nome filial FROM gateways g JOIN filiais f ON f.id=g.filial_id "
                "ORDER BY f.nome COLLATE NOCASE, g.gateway")
    pend = {}
    for r in itens:
        if r["host_id"] is None:
            p = pend.setdefault(r["gateway"] or "(sem gateway)", {"gateway": r["gateway"], "pcs": 0, "nomes": []})
            p["pcs"] += 1
            if len(p["nomes"]) < 6:
                p["nomes"].append(r["hostname"])
    return {"itens": itens, "pendentes": sorted(pend.values(), key=lambda x: -x["pcs"]), "gateways": vinc}


def csv_inventario(inv):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["PC", "Usuario", "Filial", "IP", "Mascara", "Gateway", "MAC", "DNS", "Windows", "Versao", "Build",
                "Arquitetura", "Fabricante", "Modelo", "Serie", "Processador", "RAM (GB)", "Discos", "Primeiro envio",
                "Ultimo envio", "Versao do agente", "AnyDesk", "Login do Windows (agente)"])
    for r in inv["itens"]:
        x = r["dados"]
        w.writerow([r["hostname"], nome_usuario_txt(r), r["filial"] or "(gateway sem filial)", r["ip"], x.get("mascara"),
                    r["gateway"], x.get("mac"), ", ".join(x.get("dns") or []), x.get("so"), x.get("versao"),
                    x.get("build"), x.get("arquitetura"), x.get("fabricante"), x.get("modelo"), x.get("serie"),
                    x.get("cpu"), num_br(x.get("ram_gb"), 1),
                    " + ".join(f"{dk.get('modelo')} {dk.get('tamanho_gb')} GB {dk.get('tipo') or ''}".strip()
                               for dk in x.get("discos") or []),
                    r["primeiro_envio"], r["ultimo_envio"], x.get("agente_versao"), x.get("anydesk") or "",
                    r["usuario"]])
    return ("﻿" + buf.getvalue()).encode("utf-8")

# ================================================================ TIPOS E INVENTARIO GERAL (v3.12)
def mapa_tipos(db):
    return {r["nome"].lower(): r["nome"] for r in db.q("SELECT nome FROM tipos_dispositivo")}


def tipos_dispositivo(db):
    uso = {}
    for r in db.q("SELECT TRIM(tipo) t, COUNT(*) n FROM hosts GROUP BY TRIM(tipo) COLLATE NOCASE"):
        k = (r["t"] or "Outro").lower()
        uso[k] = uso.get(k, 0) + r["n"]
    return [dict(nome=r["nome"], ordem=r["ordem"], dispositivos=uso.get(r["nome"].lower(), 0),
                 travado=r["nome"].lower() in TIPOS_TRAVADOS)
            for r in db.q("SELECT nome, ordem FROM tipos_dispositivo ORDER BY ordem, nome COLLATE NOCASE")]


def adicionar_tipo(db, nome):
    nome = " ".join(str(nome or "").split())[:60]
    if not nome:
        raise ValueError("Informe o nome do tipo.")
    if nome.lower() in mapa_tipos(db):
        raise ValueError(f"O tipo '{nome}' ja esta na lista.")
    db.x("INSERT INTO tipos_dispositivo VALUES (?, (SELECT COALESCE(MAX(ordem), 0) + 1 FROM tipos_dispositivo), ?)",
         (nome, agora()))
    log.info("Tipos: '%s' adicionado", nome)
    return nome


def excluir_tipo(db, nome):
    nome = " ".join(str(nome or "").split())
    t = next((x for x in tipos_dispositivo(db) if x["nome"].lower() == nome.lower()), None)
    if not t:
        raise LookupError(f"Tipo '{nome}' nao esta na lista.")
    if t["travado"]:
        raise ValueError(f"'{t['nome']}' nao pode sair da lista (usado pelo agente ou pelo roteador da filial).")
    if t["dispositivos"]:
        raise ValueError(f"'{t['nome']}' esta em uso por {t['dispositivos']} dispositivo(s): troque o tipo deles antes.")
    db.x("DELETE FROM tipos_dispositivo WHERE nome=?", (t["nome"],))
    log.info("Tipos: '%s' excluido", t["nome"])
    return t["nome"]


def dados_equipamentos(db):
    """Inventario geral: cada dispositivo cadastrado nas filiais + PCs do agente sem filial. O PC do agente ja e o
    dispositivo tipo PC da filial (inventario.host_id): aparece uma vez so, com os dados do agente."""
    tipos = mapa_tipos(db)
    invs = {}
    for r in db.q("SELECT id, host_id, hostname, nome_usuario, ip, dados, ultimo_envio FROM inventario ORDER BY id"):
        invs.setdefault(r["host_id"], []).append(r)
    itens = []

    def item(h, i):
        x = json.loads(i["dados"]) if i else {}
        tp = (h["tipo"] if h else "") or ("PC" if i and not h else "Outro")
        return dict(chave=("h%d" % h["id"]) if h else "i%d" % i["id"], host_id=h["id"] if h else None,
                    inv_id=i["id"] if i else None, tipo=tipos.get(tp.strip().lower(), tp.strip()),
                    nome=(h["nome"] if h else "") or (i["hostname"] if i else ""), hostname=i["hostname"] if i else "",
                    nome_usuario=i["nome_usuario"] if i else "", endereco=h["endereco"] if h else i["ip"],
                    status=(((status_pc(h["status"], i["ultimo_envio"]) if i else h["status"]) if h["ativo"] else "PAUSADO")
                            if h else None),
                    ultimo_ping=h["ultimo_ping"] if h else None, principal=bool(h["principal"]) if h else False,
                    origem="agente" if i else "cadastro", filial_id=h["filial_id"] if h else None,
                    filial=h["filial"] if h else None, fabricante=x.get("fabricante") or "",
                    modelo=x.get("modelo") or "", serie=x.get("serie") or "", ultimo_envio=i["ultimo_envio"] if i else None)

    for h in db.q("SELECT h.id, h.tipo, h.nome, h.endereco, h.status, h.ativo, h.ultimo_ping, h.principal, h.origem, "
                  "h.filial_id, f.nome filial FROM hosts h LEFT JOIN filiais f ON f.id=h.filial_id"):
        lst = invs.get(h["id"]) or []
        itens.append(item(h, lst.pop(0) if lst else None))
    for chave, lst in invs.items():   # PC do agente sem filial (gateway sem filial) ou sobra de vinculo
        for i in lst:
            itens.append(item(None, i))
    ordem = {r["nome"].lower(): r["ordem"] for r in db.q("SELECT nome, ordem FROM tipos_dispositivo")}
    itens.sort(key=lambda x: (x["filial"] is None, (x["filial"] or "").lower(), ordem.get(x["tipo"].lower(), 999),
                              (x["nome"] or x["endereco"] or "").lower()))
    filiais = db.q("SELECT id, nome FROM filiais ORDER BY nome COLLATE NOCASE")
    return dict(itens=itens, tipos=tipos_dispositivo(db), filiais=filiais)


def filtrar_equipamentos(itens, qs):
    tp = ((qs.get("tipo") or [""])[0]).strip().lower()
    fl = ((qs.get("filial") or [""])[0]).strip()
    return [x for x in itens if (not tp or tp == "todos" or x["tipo"].lower() == tp)
            and (not fl or (fl == "sem" and x["filial_id"] is None) or str(x["filial_id"]) == fl)]


def csv_equipamentos(itens):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Filial", "Tipo", "Nome", "IP / endereco", "Status do ping", "Origem", "Usuario", "Fabricante",
                "Modelo", "Serie", "Ultimo ping", "Ultimo envio do agente"])
    for x in itens:
        w.writerow([x["filial"] or "(sem filial)", x["tipo"], x["nome"], x["endereco"], x["status"] or "",
                    "agente" if x["origem"] == "agente" else "cadastro",
                    nome_usuario_txt(x) if x["inv_id"] else "", x["fabricante"], x["modelo"], x["serie"],
                    x["ultimo_ping"] or "", x["ultimo_envio"] or ""])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")



def chave_agente(db, nova=False):
    r = db.q("SELECT valor FROM estado WHERE chave='chave_agente'")
    if r and not nova:
        return r[0]["valor"]
    v = secrets.token_urlsafe(24)
    db.x("INSERT OR REPLACE INTO estado (chave, valor) VALUES ('chave_agente', ?)", (v,))
    if nova:
        log.warning("Chave dos agentes trocada: agentes instalados com a chave antiga param de enviar ate reinstalar")
    return v


def endereco_para_agentes(cfg, host_header):
    if cfg.endereco_agentes:
        return cfg.endereco_agentes
    h = (host_header or "").strip()
    if h.startswith("["):
        h = h[1:h.find("]")]
    else:
        h = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    if h and h.lower() not in ("localhost", "127.0.0.1", "::1"):
        return h
    return socket.gethostname()


def _preencher(app, txt, servidor, gerado):
    for k, v in (("__SERVIDOR__", servidor), ("__CHAVE__", chave_agente(app.db)),
                 ("__PINO__", app.impressao or ""), ("__GERADO__", gerado)):
        txt = txt.replace(k, v)
    return txt


def gerar_agente(app, host_header, qual):
    """Monta o .bat do agente (instalar ou desinstalar) com servidor, chave e impressao do certificado."""
    pasta = PASTA_PROGRAMA / "agente"
    if qual == "desinstalar":
        txt = (pasta / "desinstalar_agente.bat").read_text(encoding="utf-8")
    else:
        end = endereco_para_agentes(app.cfg, host_header)
        servidor = f"https://{'[' + end + ']' if ':' in end else end}:{app.cfg.porta_agente}"
        bat = _preencher(app, (pasta / "instalar_agente.bat").read_text(encoding="utf-8"), servidor, agora())
        ps1 = _preencher(app, (pasta / "agente.ps1").read_text(encoding="utf-8"), servidor, agora())
        txt = bat.rstrip() + "\n#AGENTE_PS1#\n" + ps1
    txt = txt.replace("\r\n", "\n").replace("\n", "\r\n")
    return txt.encode("ascii", "replace")


RE_VERSAO_AGENTE = re.compile(r"^\$AgenteVersao = '([0-9][0-9.]{0,15})'", re.M)
RE_SERVIDOR_AGENTE = re.compile(r"^https://[A-Za-z0-9.\-]{1,253}(:\d{1,5})?$|^https://\[[0-9A-Fa-f:.]{2,45}\](:\d{1,5})?$")


def versao_publicada():
    """Versao do agente\\agente.ps1 desta pasta (a que os PCs devem ter). None se o arquivo nao tem versao."""
    try:
        m = RE_VERSAO_AGENTE.search((PASTA_PROGRAMA / "agente" / "agente.ps1").read_text(encoding="utf-8"))
    except OSError:
        return None
    return m.group(1) if m else None


def pacote_atualizacao(app, servidor):
    """Script do agente para a atualizacao automatica, com o MESMO servidor/chave/certificado que o PC usa.
    Sempre os mesmos bytes para o mesmo PC (o SHA-256 anunciado tem que bater com o baixado)."""
    ps1 = (PASTA_PROGRAMA / "agente" / "agente.ps1").read_text(encoding="utf-8")
    m = RE_VERSAO_AGENTE.search(ps1)
    if not m or not app.impressao:
        return None
    ps1 = _preencher(app, ps1, servidor, f"atualizacao automatica para a versao {m.group(1)}")
    corpo = b"\xef\xbb\xbf" + ps1.replace("\r\n", "\n").replace("\n", "\r\n").encode("ascii", "replace")
    return dict(versao=m.group(1), sha256=hashlib.sha256(corpo).hexdigest().upper(), tamanho=len(corpo), corpo=corpo)


def servidor_do_agente(handler):
    """Endereco que o PC usa para falar com este servidor (vai igual dentro do script atualizado)."""
    s = (handler.headers.get("X-Agente-Servidor") or "").strip()
    if RE_SERVIDOR_AGENTE.match(s):
        return s
    return "https://" + (handler.headers.get("Host") or "").strip()


# ---------------------------------------------------------------- monitoramento dos PCs (v3.3)
TABELAS_PC = ("pc_volumes", "pc_volumes_dia", "pc_metricas", "pc_ram_dia", "pc_apps", "pc_apps_eventos",
              "pc_rede", "pc_rede_dia", "pc_auditoria", "pc_servicos", "servicos_lista", "programas_pc")
RE_DATA = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _num(v, lo=0.0, hi=1e9):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if lo <= x <= hi else None


def _txt(v, n):
    return str(v if v is not None else "").strip()[:n]


def validar_monitoramento(d):
    """Parte 'monitoramento' do envio do agente 1.1 (None no agente 1.0)."""
    m = d.get("monitoramento") if isinstance(d, dict) else None
    if not isinstance(m, dict):
        return None
    vols = []
    for v in m.get("volumes") if isinstance(m.get("volumes"), list) else []:
        if not isinstance(v, dict) or len(vols) >= 26:
            continue
        letra = _txt(v.get("letra"), 3).upper()
        tot, liv = _num(v.get("total_gb"), 0, 1e6), _num(v.get("livre_gb"), 0, 1e6)
        if not re.match(r"^[A-Z]:$", letra) or not tot or liv is None or any(x["letra"] == letra for x in vols):
            continue
        tipo = _txt(v.get("tipo"), 10).upper()
        vols.append(dict(letra=letra, rotulo=_txt(v.get("rotulo"), 60), sistema=_txt(v.get("sistema"), 20),
                         tipo=tipo if tipo in ("SSD", "HDD") else "", modelo=_txt(v.get("modelo"), 120),
                         barramento=_txt(v.get("barramento"), 20), total_gb=round(tot, 2),
                         livre_gb=round(min(liv, tot), 2)))
    mem, ram = m.get("memoria"), None
    if isinstance(mem, dict):
        t, livre = _num(mem.get("total_mb"), 1, 1e8), _num(mem.get("livre_mb"), 0, 1e8)
        if t and livre is not None:
            ram = dict(total_mb=round(t), livre_mb=round(min(livre, t)))
    procs = []
    for x in m.get("processos") if isinstance(m.get("processos"), list) else []:
        if isinstance(x, dict) and _txt(x.get("nome"), 80) and len(procs) < 30:
            procs.append(dict(nome=_txt(x.get("nome"), 80), descricao=_txt(x.get("descricao"), 120),
                              qtd=int(_num(x.get("qtd"), 0, 1e6) or 1), ram_mb=round(_num(x.get("ram_mb"), 0, 1e8) or 0)))
    procs.sort(key=lambda x: -x["ram_mb"])
    apps = None
    if isinstance(m.get("apps"), list):
        apps, vistos = [], set()
        for a in m["apps"][:5000]:
            if not isinstance(a, dict) or not _txt(a.get("nome"), 200):
                continue
            x = dict(nome=_txt(a.get("nome"), 200), versao=_txt(a.get("versao"), 80),
                     fabricante=_txt(a.get("fabricante"), 120), instalado_em=_txt(a.get("instalado_em"), 10),
                     escopo="usuario" if a.get("escopo") == "usuario" else "maquina")
            # v3.14 (agente 1.6): so programa instalado para todos os usuarios pode ser desinstalado pelo painel
            x["remover"] = a.get("remover") if a.get("remover") in ("msi", "silencioso") and x["escopo"] == "maquina" \
                else ""
            if not RE_DATA.match(x["instalado_em"]):
                x["instalado_em"] = ""
            x["chave"] = (x["nome"] + "|" + x["versao"]).lower()
            if x["chave"] not in vistos:
                vistos.add(x["chave"])
                apps.append(x)
    return dict(volumes=vols, memoria=ram, processos=procs, apps=apps, rede=_validar_rede(m.get("rede")),
                servicos=validar_servicos(m.get("servicos")),
                apps_hash=_txt(m.get("apps_hash"), 64), apps_qtd=int(_num(m.get("apps_qtd"), 0, 1e6) or 0))


def _validar_rede(r):
    """Bytes recebidos/enviados no periodo (agente 1.4). None se faltar ou nao fizer sentido."""
    if not isinstance(r, dict):
        return None
    seg = _num(r.get("segundos"), 30, 86400 * 7)
    rx, tx = _num(r.get("rx_bytes"), 0, 1e15), _num(r.get("tx_bytes"), 0, 1e15)
    if not seg or rx is None or tx is None or max(rx, tx) * 8 / 1e6 / seg > 100000:  # acima de 100 Gbps: lixo
        return None
    return dict(placa=_txt(r.get("placa"), 120), seg=int(round(seg)), rx_mb=round(rx / 1e6, 3), tx_mb=round(tx / 1e6, 3),
                rx_pico=round(_num(r.get("rx_pico_mbps"), 0, 100000) or 0, 3),
                tx_pico=round(_num(r.get("tx_pico_mbps"), 0, 100000) or 0, 3))


# ---------------------------------------------------------------- programas permitidos (v3.11)
RE_PALAVRA_VERSAO = re.compile(r"^v?\d+(?:[.\-]\d+)*$", re.I)


def nome_base(nome):
    """Nome do programa sem a versao: tira as palavras que sao so numero de versao (2.3.8, 2015-2022, v14, 2026).
    Numero grudado em outra palavra fica (7-Zip, 64-bit, x64). Ex.: 'Python 3.12.10 (64-bit)' -> 'Python (64-bit)'."""
    nome = " ".join(str(nome or "").split())
    s = " ".join(p for p in nome.split(" ") if not RE_PALAVRA_VERSAO.match(p))
    s = re.sub(r"\s+-(?=\s+-|\s*$)", "", s).strip(" -")
    return s or nome


# Setor do PC (v3.13): a sigla no fim do nome, no padrao de nomes que o Chamados tambem le
# (DESK/NOTE + 6 digitos + "-SIGLA", ex.: NOTE004010-TI -> TI). Fora do padrao: sem setor ("").
RE_NOME_PC = re.compile(r"^(?:DESK|NOTE)\d{6}-([A-Za-z0-9.]+)$", re.I)
RE_SETOR = re.compile(r"^[A-Za-z0-9.]{1,20}$")


def setor_do_pc(hostname):
    m = RE_NOME_PC.match(str(hostname or "").strip())
    return m.group(1).upper() if m else ""


# Regra de um programa num PC (v3.13): excecao do PC; senao excecao do setor do PC; senao a regra geral do catalogo.
# A mesma expressao serve o aviso na instalacao, a Saude, a Visao geral e o catalogo. {inv} = coluna ou ? do PC
# (aparece duas vezes). setor_pc() = setor_do_pc, registrada na conexao.
REGRA_PC = ("COALESCE((SELECT x.permitido FROM programas_pc x WHERE x.inv_id={inv} AND x.programa_id=p.id), "
            "(SELECT s.permitido FROM programas_setor s JOIN inventario i ON i.id={inv} "
            "WHERE s.programa_id=p.id AND s.setor=setor_pc(i.hostname)), "
            "CASE WHEN p.aguardando=1 THEN 2 ELSE p.permitido END)")
# resultado da regra: 1 = permitido, 0 = negado, 2 = aguardando definicao (ninguem decidiu a regra geral)
ESTADOS = {1: "permitido", 0: "negado", 2: "aguardando"}


def _estado_programa(con, inv_id, base, fabricante):
    r = con.execute("SELECT " + REGRA_PC.format(inv="?") + " FROM programas p WHERE p.base=? AND p.fabricante=?",
                    (inv_id, inv_id, base, fabricante)).fetchone()
    return r[0] if r else 2


def _regra_geral(permitido, aguardando):
    return "aguardando" if aguardando else "permitido" if permitido else "negado"


def nao_permitidos(db, inv_id=None, estado=0):
    """Programas instalados negados (estado 0) ou aguardando definicao (estado 2), por PC: {inv_id: [dict(...)]}."""
    f, a = (" AND a.inv_id=?", [inv_id]) if inv_id else ("", [])
    res = {}
    for r in db.q("SELECT a.inv_id, a.nome, a.versao, a.fabricante, p.id programa_id FROM pc_apps a "
                  "JOIN programas p ON p.base=a.base AND p.fabricante=a.fabricante WHERE "
                  + REGRA_PC.format(inv="a.inv_id") + "=" + str(int(estado)) + f
                  + " ORDER BY a.nome COLLATE NOCASE", a):
        res.setdefault(r["inv_id"], []).append(r)
    return res


def dados_programas(db):
    """Catalogo: cada programa (nome sem versao + fabricante) com quantos PCs tem e quantos estao sem permissao."""
    itens = db.q(
        "SELECT p.id, p.base, p.fabricante, p.permitido, p.aguardando, p.primeiro_visto, p.alterado, "
        "COUNT(DISTINCT a.inv_id) pcs, "
        "COUNT(DISTINCT CASE WHEN " + REGRA_PC.format(inv="a.inv_id") + "=0 THEN a.inv_id END) pcs_sem_permissao, "
        "COUNT(DISTINCT CASE WHEN " + REGRA_PC.format(inv="a.inv_id") + "=2 THEN a.inv_id END) pcs_aguardando, "
        "(SELECT COUNT(*) FROM programas_pc x WHERE x.programa_id=p.id) excecoes, "
        "(SELECT COUNT(*) FROM programas_pc x WHERE x.programa_id=p.id AND x.permitido=0) excecoes_nao, "
        "(SELECT COUNT(*) FROM programas_setor s WHERE s.programa_id=p.id) excecoes_setor, "
        "(SELECT COUNT(*) FROM programas_pc x WHERE x.programa_id=p.id AND (p.aguardando=1 OR x.permitido<>p.permitido)) "
        "+ (SELECT COUNT(*) FROM programas_setor s WHERE s.programa_id=p.id "
        "AND (p.aguardando=1 OR s.permitido<>p.permitido)) diferentes "
        "FROM programas p LEFT JOIN pc_apps a ON p.base=a.base AND p.fabricante=a.fabricante "
        "GROUP BY p.id ORDER BY p.aguardando DESC, p.permitido, p.base COLLATE NOCASE, p.fabricante COLLATE NOCASE")
    vistos = {}
    for r in db.q("SELECT DISTINCT p.id, a.nome, a.versao FROM programas p JOIN pc_apps a ON p.base=a.base "
                  "AND p.fabricante=a.fabricante"):
        v = vistos.setdefault(r["id"], (set(), set()))
        v[0].add(r["nome"])
        v[1].add(r["versao"])
    for x in itens:
        x["permitido"], x["aguardando"] = bool(x["permitido"]), bool(x["aguardando"])
        # v3.13: situacao = regra geral (aguardando / permitido / negado); com_excecao = algum setor ou PC diferente
        x["situacao"] = _regra_geral(x["permitido"], x["aguardando"])
        x["com_excecao"] = bool(x["diferentes"])
        nomes, versoes = vistos.get(x["id"], (set(), set()))
        x["nomes"] = sorted(nomes)[:5]
        x["versoes"] = sorted(v for v in versoes if v)[:8]
    pcs_est = {r["e"]: r["n"] for r in db.q(
        "SELECT " + REGRA_PC.format(inv="a.inv_id") + " e, COUNT(DISTINCT a.inv_id) n FROM pc_apps a JOIN programas p "
        "ON p.base=a.base AND p.fabricante=a.fabricante GROUP BY 1")}
    return dict(itens=itens, resumo=dict(total=len(itens), permitidos=sum(1 for x in itens if x["permitido"]),
                                         nao_permitidos=sum(1 for x in itens if not x["permitido"]),
                                         pcs_com_nao_permitido=pcs_est.get(0, 0), pcs_com_aguardando=pcs_est.get(2, 0),
                                         excecoes=sum(x["excecoes"] for x in itens),
                                         excecoes_setor=sum(x["excecoes_setor"] for x in itens),
                                         com_excecao=sum(1 for x in itens if x["com_excecao"]),
                                         **{"sit_" + k: sum(1 for x in itens if x["situacao"] == k)
                                            for k in ("aguardando", "permitido", "negado")}))


def permitir_programas(db, ids, permitido):
    """Regra geral. permitido True = permitido, False = negado (os dois tiram do aguardando),
    None = volta para aguardando definicao."""
    ids = [int(i) for i in ids or []][:5000]
    if not ids:
        raise ValueError("Nenhum programa escolhido.")
    marc = ",".join("?" * len(ids))
    if permitido is None:
        nomes = db.q(f"SELECT base, fabricante FROM programas WHERE id IN ({marc}) AND aguardando=0", ids)
        db.x(f"UPDATE programas SET aguardando=1, permitido=0, alterado=? WHERE id IN ({marc})", (agora(), *ids))
        texto = "voltou para AGUARDANDO DEFINICAO"
    else:
        nomes = db.q(f"SELECT base, fabricante FROM programas WHERE id IN ({marc}) AND (permitido<>? OR aguardando=1)",
                     (*ids, int(permitido)))
        db.x(f"UPDATE programas SET permitido=?, aguardando=0, alterado=? WHERE id IN ({marc})",
             (int(permitido), agora(), *ids))
        texto = "PERMITIDO" if permitido else "NEGADO"
    for n in nomes[:50]:
        log.info("Programas: %s (%s) %s para todos os PCs", n["base"], n["fabricante"] or "sem fabricante", texto)
    if len(nomes) > 50:
        log.info("Programas: mais %d programa(s) %s", len(nomes) - 50, texto)
    return len(nomes)


def permitir_no_pc(db, inv_id, programa_id, permitido):
    """Excecao de um PC. permitido True = permitido so neste PC, False = nao permitido so neste PC,
    None = tira a excecao (o PC volta para a regra geral). Vale tambem para programa que o PC ainda nao tem."""
    pc = db.q("SELECT hostname FROM inventario WHERE id=?", (inv_id,))
    if not pc:
        raise LookupError("PC nao encontrado")
    p = db.q("SELECT base, fabricante FROM programas WHERE id=?", (programa_id,))
    if not p:
        raise LookupError("Programa nao encontrado no catalogo")
    if permitido is None:
        db.x("DELETE FROM programas_pc WHERE inv_id=? AND programa_id=?", (inv_id, programa_id))
    else:
        db.x("INSERT INTO programas_pc (inv_id, programa_id, criado_em, permitido) VALUES (?,?,?,?) "
             "ON CONFLICT (inv_id, programa_id) DO UPDATE SET permitido=excluded.permitido, criado_em=excluded.criado_em "
             "WHERE programas_pc.permitido<>excluded.permitido", (inv_id, programa_id, agora(), int(permitido)))
    log.info("Programas: %s (%s) %s no PC %s", p[0]["base"], p[0]["fabricante"] or "sem fabricante",
             "excecao retirada (volta para a regra geral)" if permitido is None
             else "PERMITIDO so" if permitido else "NEGADO so", pc[0]["hostname"])


def permitir_setor(db, setor, programa_id, permitido):
    """Excecao de um setor (v3.13): vale para os PCs com essa sigla no nome que nao tem excecao propria.
    permitido True / False / None (tira). O setor nao precisa ter PC agora."""
    setor = str(setor or "").strip().upper()
    if not RE_SETOR.match(setor):
        raise ValueError("Setor invalido: use a sigla do nome do PC (ex.: TI, USI, FIN).")
    p = db.q("SELECT base, fabricante FROM programas WHERE id=?", (programa_id,))
    if not p:
        raise LookupError("Programa nao encontrado no catalogo")
    if permitido is None:
        db.x("DELETE FROM programas_setor WHERE setor=? AND programa_id=?", (setor, programa_id))
    else:
        db.x("INSERT INTO programas_setor (setor, programa_id, permitido, criado_em) VALUES (?,?,?,?) "
             "ON CONFLICT (setor, programa_id) DO UPDATE SET permitido=excluded.permitido, criado_em=excluded.criado_em "
             "WHERE programas_setor.permitido<>excluded.permitido", (setor, programa_id, int(permitido), agora()))
    log.info("Programas: %s (%s) %s no setor %s", p[0]["base"], p[0]["fabricante"] or "sem fabricante",
             "excecao retirada (volta para a regra geral)" if permitido is None
             else "PERMITIDO" if permitido else "NEGADO", setor)


def valor_excecao(ex_):
    """'permitido' -> True, 'negado' (ou 'nao_permitido') -> False, '' ou None -> None (tira a excecao)."""
    valores = {"permitido": True, "negado": False, "nao_permitido": False, "": None}
    if ex_ is not None and (not isinstance(ex_, str) or ex_ not in valores):
        raise ValueError("Excecao invalida: use permitido, negado ou vazio.")
    return valores.get(ex_ or "")


def _pcs_com_setor(db):
    pcs = db.q("SELECT i.id inv_id, i.hostname, f.nome filial FROM inventario i LEFT JOIN hosts h ON h.id=i.host_id "
               "LEFT JOIN filiais f ON f.id=h.filial_id ORDER BY i.hostname COLLATE NOCASE")
    for x in pcs:
        x["setor"] = setor_do_pc(x["hostname"])
    return pcs


def _versoes_excecoes(db, inv_id=None, programa_id=None):
    """{(inv_id, programa_id): [(nome, versao)]} do que o PC tem instalado de cada programa com excecao."""
    f, a = "", []
    if inv_id:
        f, a = f + " AND x.inv_id=?", a + [inv_id]
    if programa_id:
        f, a = f + " AND x.programa_id=?", a + [programa_id]
    res = {}
    for r in db.q("SELECT x.inv_id, x.programa_id, a.nome, a.versao FROM programas_pc x JOIN programas p "
                  "ON p.id=x.programa_id JOIN pc_apps a ON a.inv_id=x.inv_id AND p.base=a.base "
                  "AND p.fabricante=a.fabricante WHERE 1=1" + f, a):
        res.setdefault((r["inv_id"], r["programa_id"]), []).append((r["nome"], r["versao"]))
    return res


def dados_excecoes(db, inv_id=None):
    """Excecoes por PC (v3.13): programa, PC, filial, versao encontrada, regra geral e a excecao."""
    f, a = (" WHERE x.inv_id=?", [inv_id]) if inv_id else ("", [])
    itens = db.q("SELECT x.inv_id, x.programa_id, x.permitido, x.criado_em, p.base, p.fabricante, p.permitido geral, "
                 "p.aguardando, "
                 "i.hostname, f.nome filial FROM programas_pc x JOIN programas p ON p.id=x.programa_id "
                 "JOIN inventario i ON i.id=x.inv_id LEFT JOIN hosts h ON h.id=i.host_id "
                 "LEFT JOIN filiais f ON f.id=h.filial_id" + f
                 + " ORDER BY p.base COLLATE NOCASE, p.fabricante COLLATE NOCASE, i.hostname COLLATE NOCASE", a)
    vers = _versoes_excecoes(db, inv_id)
    for x in itens:
        x["permitido"], x["geral"] = bool(x["permitido"]), bool(x["geral"])
        x["regra"] = _regra_geral(x["geral"], x["aguardando"])
        x["setor"] = setor_do_pc(x["hostname"])
        v = vers.get((x["inv_id"], x["programa_id"]), [])
        x["instalado"] = bool(v)
        x["nomes"] = sorted({n for n, _ in v})
        x["versoes"] = sorted({ver for _, ver in v if ver})
        x["sem_efeito"] = x["regra"] == ("permitido" if x["permitido"] else "negado")   # igual a regra geral
    # v3.13: excecoes por setor, com quantos PCs o setor tem e quantos tem o programa
    pcs = _pcs_com_setor(db)
    por_setor = {}
    for x in pcs:
        if x["setor"]:
            por_setor.setdefault(x["setor"], set()).add(x["inv_id"])
    setor_pc = next((x["setor"] for x in pcs if x["inv_id"] == inv_id), "") if inv_id else None
    inst = {}
    for r in db.q("SELECT DISTINCT s.programa_id, a.inv_id FROM programas_setor s JOIN programas p ON p.id=s.programa_id "
                  "JOIN pc_apps a ON p.base=a.base AND p.fabricante=a.fabricante"):
        inst.setdefault(r["programa_id"], set()).add(r["inv_id"])
    setores = [] if setor_pc == "" else db.q(
        "SELECT s.setor, s.programa_id, s.permitido, s.criado_em, p.base, p.fabricante, p.permitido geral, p.aguardando "
        "FROM programas_setor s JOIN programas p ON p.id=s.programa_id" + (" WHERE s.setor=?" if setor_pc else "")
        + " ORDER BY p.base COLLATE NOCASE, p.fabricante COLLATE NOCASE, s.setor", (setor_pc,) if setor_pc else ())
    for x in setores:
        x["setor"] = x["setor"].upper()
        x["permitido"], x["geral"] = bool(x["permitido"]), bool(x["geral"])
        x["regra"] = _regra_geral(x["geral"], x["aguardando"])
        ids = por_setor.get(x["setor"], set())
        x["pcs"], x["instalado"] = len(ids), len(ids & inst.get(x["programa_id"], set()))
        x["sem_efeito"] = x["regra"] == ("permitido" if x["permitido"] else "negado")
    return dict(itens=itens, setores=setores, siglas=[dict(setor=k, pcs=len(v)) for k, v in sorted(por_setor.items())],
                resumo=dict(
        total=len(itens), permitido=sum(1 for x in itens if x["permitido"]),
        nao_permitido=sum(1 for x in itens if not x["permitido"]), sem_efeito=sum(1 for x in itens if x["sem_efeito"]),
        nao_instalado=sum(1 for x in itens if not x["instalado"]), pcs=len({x["inv_id"] for x in itens}),
        programas=len({x["programa_id"] for x in itens} | {x["programa_id"] for x in setores}),
        setor=len(setores), setor_permitido=sum(1 for x in setores if x["permitido"]),
        setor_sem_efeito=sum(1 for x in setores if x["sem_efeito"]), setores=len({x["setor"] for x in setores})))


def ficha_programa(db, programa_id):
    """Ficha de um programa do catalogo (v3.13): setores e PCs, com a excecao de cada um e a regra que vale."""
    p = db.q("SELECT id, base, fabricante, permitido, aguardando, primeiro_visto, alterado FROM programas WHERE id=?",
             (programa_id,))
    if not p:
        return None
    p = p[0]
    p["permitido"], p["aguardando"] = bool(p["permitido"]), bool(p["aguardando"])
    p["regra"] = _regra_geral(p["permitido"], p["aguardando"])
    inst = {}
    det = {}
    for r in db.q("SELECT a.inv_id, a.nome, a.versao, a.escopo, a.remover FROM programas p JOIN pc_apps a "
                  "ON p.base=a.base AND p.fabricante=a.fabricante WHERE p.id=?", (programa_id,)):
        inst.setdefault(r["inv_id"], []).append((r["nome"], r["versao"]))
        det.setdefault(r["inv_id"], []).append(r)
    agv = {}   # versao do agente dos PCs que tem o programa (para o botao Desinstalar, v3.14)
    if det:
        for r in db.q(f"SELECT id, dados FROM inventario WHERE id IN ({','.join('?' * len(det))})", tuple(det)):
            try:
                agv[r["id"]] = json.loads(r["dados"] or "{}").get("agente_versao")
            except ValueError:
                agv[r["id"]] = None
    ped = pedidos_desinstalar(db)
    exc_pc = {r["inv_id"]: (bool(r["permitido"]), r["criado_em"]) for r in db.q(
        "SELECT inv_id, permitido, criado_em FROM programas_pc WHERE programa_id=?", (programa_id,))}
    exc_set = {r["setor"].upper(): (bool(r["permitido"]), r["criado_em"]) for r in db.q(
        "SELECT setor, permitido, criado_em FROM programas_setor WHERE programa_id=?", (programa_id,))}
    pcs = _pcs_com_setor(db)
    for x in pcs:
        v = inst.get(x["inv_id"], [])
        e, es = exc_pc.get(x["inv_id"]), exc_set.get(x["setor"]) if x["setor"] else None
        x["excecao"], x["criado_em"] = (e[0], e[1]) if e else (None, None)
        x["excecao_setor"] = es[0] if es else None
        x["origem"] = "pc" if e else "setor" if es else "geral"
        x["estado"] = ("permitido" if e[0] else "negado") if e else ("permitido" if es[0] else "negado") if es \
            else p["regra"]
        x["permitido"] = x["estado"] == "permitido"
        x["instalado"] = bool(v)
        x["nomes"] = sorted({n for n, _ in v})
        x["versoes"] = sorted({ver for _, ver in v if ver})
        x["instalados"] = [dict(nome=a["nome"], versao=a["versao"], escopo=a["escopo"],
                                desinstalar=bloqueio_desinstalar(x["estado"], a["escopo"], a["remover"],
                                                                 agv.get(x["inv_id"])),
                                pedido=ped.get((x["inv_id"], a["nome"].lower(), a["versao"].lower())))
                           for a in det.get(x["inv_id"], [])]
    setores = []
    for st in sorted({x["setor"] for x in pcs if x["setor"]} | set(exc_set)):
        ids = [x for x in pcs if x["setor"] == st]
        es = exc_set.get(st)
        estado = ("permitido" if es[0] else "negado") if es else p["regra"]
        setores.append(dict(setor=st, pcs=len(ids), instalado=sum(1 for x in ids if x["instalado"]),
                            excecao=es[0] if es else None, criado_em=es[1] if es else None,
                            estado=estado, permitido=estado == "permitido"))
    todos = [n for v in inst.values() for n in v]
    p.update(nomes=sorted({n for n, _ in todos}), versoes=sorted({ver for _, ver in todos if ver}), pcs=pcs,
             setores=setores, sem_setor=sum(1 for x in pcs if not x["setor"]))
    return p


def regra_hoje(db):
    """Para a Auditoria e o historico (v3.13): funcao (inv_id, nome, fabricante) -> texto da regra de HOJE daquele
    programa naquele PC, ou None se o programa nao esta no catalogo. O aviso gravado na instalacao nao muda."""
    cat = {(r["base"].lower(), r["fabricante"].lower()): (r["id"], _regra_geral(r["permitido"], r["aguardando"]))
           for r in db.q("SELECT id, base, fabricante, permitido, aguardando FROM programas")}
    exc = {(r["inv_id"], r["programa_id"]): bool(r["permitido"])
           for r in db.q("SELECT inv_id, programa_id, permitido FROM programas_pc")}
    exc_set = {(r["setor"].upper(), r["programa_id"]): bool(r["permitido"])
               for r in db.q("SELECT setor, programa_id, permitido FROM programas_setor")}
    setor = {x["inv_id"]: x["setor"] for x in _pcs_com_setor(db)}

    def hoje(inv_id, nome, fabricante):
        c = cat.get((nome_base(nome).lower(), (fabricante or "").lower()))
        if not c:
            return None
        e = exc.get((inv_id, c[0]))
        if e is not None:
            return "permitido neste PC" if e else "negado neste PC"
        st = setor.get(inv_id) or ""
        e = exc_set.get((st, c[0])) if st else None
        if e is not None:
            return ("permitido" if e else "negado") + " no setor " + st
        return {"permitido": "permitido para todos", "negado": "negado", "aguardando": "aguardando definicao"}[c[1]]
    return hoje


def situacao_hoje(hoje, e):
    """Texto 'hoje: ...' para uma instalacao cuja regra mudou depois (aviso gravado x regra de agora); senao None.
    Aviso gravado (pc_apps_eventos.nao_permitido): 0 = permitido, 1 = negado, 2 = aguardando definicao."""
    if e.get("tipo") != "instalado":
        return None
    h = hoje(e["inv_id"], e["nome"], e.get("fabricante"))
    if h is None:
        return None
    agora_ = "permitido" if h.startswith("permitido") else "aguardando" if h.startswith("aguardando") else "negado"
    if agora_ == {0: "permitido", 1: "negado", 2: "aguardando"}.get(e.get("nao_permitido") or 0):
        return None
    return "hoje: " + h


def _diferenca_apps(antigos, novos):
    """Compara a lista guardada com a nova: instalados, removidos e atualizados (mesmo nome, outra versao)."""
    sairam = {k: v for k, v in antigos.items() if k not in novos}
    entraram = {k: v for k, v in novos.items() if k not in antigos}
    eventos = []
    por_nome = {}
    for k, v in sairam.items():
        por_nome.setdefault(v["nome"].lower(), []).append(v)
    for k, v in sorted(entraram.items()):
        velhos = por_nome.get(v["nome"].lower())
        if velhos:
            antes = velhos.pop(0)
            eventos.append(("atualizado", v["nome"], antes["versao"], v["versao"], v["fabricante"]))
        else:
            eventos.append(("instalado", v["nome"], "", v["versao"], v["fabricante"]))
    for lista in por_nome.values():
        for v in lista:
            eventos.append(("removido", v["nome"], v["versao"], "", v["fabricante"]))
    return sairam, entraram, eventos


def gravar_monitoramento(db, inv_id, m, ts=None):
    """Grava disco, memoria, processos e programas de um envio. Devolve True quando o servidor
    precisa da lista completa de programas (o agente manda no proximo envio)."""
    ts = ts or agora()
    dia = ts[:10]
    pedir = False
    ram_pct = None
    if m["memoria"]:
        r = m["memoria"]
        ram_pct = round(100.0 * (r["total_mb"] - r["livre_mb"]) / r["total_mb"], 1)
    disco_pct = max((round(100.0 * (v["total_gb"] - v["livre_gb"]) / v["total_gb"], 1) for v in m["volumes"]),
                    default=None)
    with db.lock:
        con = db.con
        try:
            con.execute("BEGIN")
            inv = con.execute("SELECT apps_hash, mon, hostname FROM inventario WHERE id=?", (inv_id,)).fetchone()
            con.execute("DELETE FROM pc_volumes WHERE inv_id=?", (inv_id,))
            for v in m["volumes"]:
                usado = round(v["total_gb"] - v["livre_gb"], 2)
                con.execute("INSERT INTO pc_volumes (inv_id, letra, rotulo, sistema, tipo, modelo, barramento, "
                            "total_gb, livre_gb, atualizado) VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (inv_id, v["letra"], v["rotulo"], v["sistema"], v["tipo"], v["modelo"], v["barramento"],
                             v["total_gb"], v["livre_gb"], ts))
                con.execute("INSERT INTO pc_volumes_dia (inv_id, letra, dia, total_gb, usado_gb, usado_max_gb) "
                            "VALUES (?,?,?,?,?,?) ON CONFLICT (inv_id, letra, dia) DO UPDATE SET "
                            "total_gb=excluded.total_gb, usado_gb=excluded.usado_gb, "
                            "usado_max_gb=MAX(pc_volumes_dia.usado_max_gb, excluded.usado_gb)",
                            (inv_id, v["letra"], dia, v["total_gb"], usado, usado))
            con.execute("INSERT OR REPLACE INTO pc_metricas (inv_id, ts, ram_pct, disco_pct) VALUES (?,?,?,?)",
                        (inv_id, ts, ram_pct, disco_pct))
            if ram_pct is not None:
                con.execute("INSERT INTO pc_ram_dia (inv_id, dia, soma, n, max_pct) VALUES (?,?,?,1,?) "
                            "ON CONFLICT (inv_id, dia) DO UPDATE SET soma=soma+excluded.soma, n=n+1, "
                            "max_pct=MAX(pc_ram_dia.max_pct, excluded.max_pct)", (inv_id, dia, ram_pct, ram_pct))
            rede = m.get("rede")
            if rede:
                con.execute("INSERT OR REPLACE INTO pc_rede (inv_id, ts, seg, rx_mb, tx_mb, rx_pico, tx_pico) "
                            "VALUES (?,?,?,?,?,?,?)", (inv_id, ts, rede["seg"], rede["rx_mb"], rede["tx_mb"],
                                                      rede["rx_pico"], rede["tx_pico"]))
                con.execute("INSERT INTO pc_rede_dia (inv_id, dia, seg, rx_mb, tx_mb, rx_pico, tx_pico) "
                            "VALUES (?,?,?,?,?,?,?) ON CONFLICT (inv_id, dia) DO UPDATE SET seg=seg+excluded.seg, "
                            "rx_mb=rx_mb+excluded.rx_mb, tx_mb=tx_mb+excluded.tx_mb, "
                            "rx_pico=MAX(pc_rede_dia.rx_pico, excluded.rx_pico), "
                            "tx_pico=MAX(pc_rede_dia.tx_pico, excluded.tx_pico)",
                            (inv_id, dia, rede["seg"], rede["rx_mb"], rede["tx_mb"], rede["rx_pico"], rede["tx_pico"]))
            apps_qtd = m["apps_qtd"]
            if m["apps"] is not None:
                antigos = {r["chave"]: dict(r) for r in con.execute(
                    "SELECT chave, nome, versao, fabricante FROM pc_apps WHERE inv_id=?", (inv_id,))}
                novos = {a["chave"]: a for a in m["apps"]}
                sairam, entraram, eventos = _diferenca_apps(antigos, novos)
                for k in sairam:
                    con.execute("DELETE FROM pc_apps WHERE inv_id=? AND chave=?", (inv_id, k))
                for a in novos.values():
                    base = nome_base(a["nome"])
                    con.execute("INSERT INTO pc_apps (inv_id, chave, nome, versao, fabricante, instalado_em, escopo, "
                                "visto_desde, base, remover) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT (inv_id, chave) "
                                "DO UPDATE SET nome=excluded.nome, fabricante=excluded.fabricante, "
                                "instalado_em=excluded.instalado_em, escopo=excluded.escopo, base=excluded.base, "
                                "remover=excluded.remover",
                                (inv_id, a["chave"], a["nome"], a["versao"], a["fabricante"], a["instalado_em"],
                                 a["escopo"], ts, base, a["remover"]))
                    # v3.11: programa nunca visto entra no catalogo (v3.13: aguardando definicao)
                    con.execute("INSERT OR IGNORE INTO programas (base, fabricante, primeiro_visto) VALUES (?,?,?)",
                                (base, a["fabricante"], ts))
                if antigos:  # a primeira lista de cada PC e a base: nao vira centenas de "instalado"
                    for tipo, nome, va, vn, fab in eventos:
                        # aviso: 0 = permitido, 1 = negado, 2 = aguardando definicao (v3.13)
                        est = _estado_programa(con, inv_id, nome_base(nome), fab) if tipo == "instalado" else 1
                        np_ = {1: 0, 0: 1, 2: 2}[est]
                        con.execute("INSERT INTO pc_apps_eventos (inv_id, ts, tipo, nome, versao_antes, versao, "
                                    "fabricante, nao_permitido) VALUES (?,?,?,?,?,?,?,?)",
                                    (inv_id, ts, tipo, nome, va, vn, fab, np_))
                        if np_ == 1:
                            log.warning("PROGRAMA NAO PERMITIDO instalado em %s: %s %s (%s)",
                                        inv["hostname"] if inv else inv_id, nome, vn, fab or "sem fabricante")
                        elif np_ == 2:
                            log.info("Programa AGUARDANDO DEFINICAO instalado em %s: %s %s (%s)",
                                     inv["hostname"] if inv else inv_id, nome, vn, fab or "sem fabricante")
                con.execute("UPDATE inventario SET apps_hash=? WHERE id=?", (m["apps_hash"], inv_id))
                apps_qtd = len(novos)
            elif m["apps_hash"] and inv is not None and m["apps_hash"] != inv["apps_hash"]:
                pedir = True
            foto = dict(memoria=m["memoria"], ram_pct=ram_pct, processos=m["processos"], apps_qtd=apps_qtd,
                        placa_rede=rede["placa"] if rede else (json.loads(inv["mon"]).get("placa_rede") if inv and inv["mon"] else None))
            con.execute("UPDATE inventario SET mon=?, mon_ts=? WHERE id=?",
                        (json.dumps(foto, ensure_ascii=False), ts, inv_id))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    return pedir


def _limites(cfg):
    return dict(disco_atencao=cfg.disco_atencao, disco_critico=cfg.disco_critico, ram_atencao=cfg.ram_atencao,
                proc_gb=cfg.proc_gb, proc_pct=cfg.proc_pct, intervalo_min=cfg.intervalo_metricas_min)


NIVEIS = {"critico": 3, "atencao": 2, "sem_dados": 1, "ok": 0}


def _item_saude(r, vols, media1h, cfg, agora_dt):
    """Situacao de um PC: discos, memoria, processos e alertas."""
    mon = json.loads(r["mon"]) if r.get("mon") else None
    it = dict(id=r["id"], hostname=r["hostname"], nome_usuario=r["nome_usuario"], filial=r["filial"], filial_id=r["filial_id"],
              host_id=r["host_id"], status=status_pc(r["status"], r["ultimo_envio"]), ultimo_envio=r["ultimo_envio"],
              mon_ts=r.get("mon_ts"),
              agente_versao=json.loads(r["dados"]).get("agente_versao") if r.get("dados") else None,
              volumes=[], ram=None, processos=[], apps_qtd=None, alertas=[], nivel="ok")
    for v in vols:
        usado = round(v["total_gb"] - v["livre_gb"], 2)
        pct = round(100.0 * usado / v["total_gb"], 1) if v["total_gb"] else 0
        nv = "critico" if pct > cfg.disco_critico else "atencao" if pct > cfg.disco_atencao else "ok"
        it["volumes"].append(dict(letra=v["letra"], rotulo=v["rotulo"], sistema=v["sistema"], tipo=v["tipo"],
                                  modelo=v["modelo"], barramento=v["barramento"], total_gb=v["total_gb"],
                                  livre_gb=v["livre_gb"], usado_gb=usado, pct=pct, nivel=nv))
        if nv != "ok":
            it["alertas"].append(dict(nivel=nv, tipo="disco", texto=f"Disco {v['letra']} {num_br(pct, 0)}% cheio "
                                                                     f"({num_br(v['livre_gb'], 1)} GB livres)"))
    if not mon:
        it["nivel"] = "sem_dados"
        it["alertas"].append(dict(nivel="sem_dados", tipo="agente", texto="Agente sem monitoramento (versao antiga): "
                                                                         "rode o instalador novo"))
        return it
    it["apps_qtd"] = mon.get("apps_qtd")
    mem = mon.get("memoria")
    if mem:
        m1 = media1h.get(r["id"])
        uso = mon.get("ram_pct")
        nv = "atencao" if (m1 if m1 is not None else uso or 0) > cfg.ram_atencao else "ok"
        it["ram"] = dict(total_mb=mem["total_mb"], livre_mb=mem["livre_mb"], uso_mb=mem["total_mb"] - mem["livre_mb"],
                         pct=uso, media_1h=round(m1, 1) if m1 is not None else None, nivel=nv)
        if nv != "ok":
            it["alertas"].append(dict(nivel=nv, tipo="ram", texto=f"Memoria RAM em {num_br(it['ram']['media_1h'] or uso, 0)}% "
                                                                  "(media da ultima hora)"))
    lim_mb = min(cfg.proc_gb * 1024, (mem["total_mb"] * cfg.proc_pct / 100) if mem else cfg.proc_gb * 1024)
    for x in mon.get("processos") or []:
        x = dict(x, excessivo=x["ram_mb"] > lim_mb)
        it["processos"].append(x)
        if x["excessivo"]:
            it["alertas"].append(dict(nivel="atencao", tipo="processo",
                                      texto=f"{x['descricao'] or x['nome']} usando {num_br(x['ram_mb'] / 1024, 1)} GB"
                                            + (f" ({x['qtd']} processos)" if x["qtd"] > 1 else "")))
    it["lim_proc_mb"] = round(lim_mb)
    try:
        parado = (agora_dt - datetime.strptime(it["mon_ts"], FMT)).total_seconds() > 86400
    except (TypeError, ValueError):
        parado = True
    if parado:
        it["alertas"].append(dict(nivel="sem_dados", tipo="agente", texto="Sem dados ha mais de 1 dia (PC desligado "
                                                                         "ou fora da rede)"))
    it["nivel"] = max((a["nivel"] for a in it["alertas"]), key=NIVEIS.get, default="ok")
    return it


def _linhas_saude(db, where="", args=()):
    return db.q("SELECT i.id, i.hostname, i.nome_usuario, i.ultimo_envio, i.mon, i.mon_ts, i.dados, i.host_id, h.filial_id, "
                "h.status, f.nome filial FROM inventario i LEFT JOIN hosts h ON h.id=i.host_id "
                "LEFT JOIN filiais f ON f.id=h.filial_id " + where, args)


def _mbps(mb, seg):
    return round(mb * 8 / seg, 3) if seg else None


def rede_resumo(db, inv_id=None):
    """Por PC: media de download/upload da ultima hora (Mbps) e total/pico das ultimas 24 h."""
    agora_dt = datetime.now()
    f, a = (" AND inv_id=?", [inv_id]) if inv_id else ("", [])
    r1 = {r["inv_id"]: r for r in db.q("SELECT inv_id, SUM(seg) s, SUM(rx_mb) rx, SUM(tx_mb) tx FROM pc_rede "
                                        "WHERE ts >= ?" + f + " GROUP BY inv_id",
                                        [(agora_dt - timedelta(hours=1)).strftime(FMT)] + a)}
    res = {}
    for r in db.q("SELECT inv_id, SUM(rx_mb) rx, SUM(tx_mb) tx, MAX(rx_pico) prx, MAX(tx_pico) ptx, MAX(ts) ult "
                  "FROM pc_rede WHERE ts >= ?" + f + " GROUP BY inv_id", [(agora_dt - timedelta(hours=24)).strftime(FMT)] + a):
        h = r1.get(r["inv_id"])
        res[r["inv_id"]] = dict(rx_mbps_1h=_mbps(h["rx"], h["s"]) if h else None, tx_mbps_1h=_mbps(h["tx"], h["s"]) if h else None,
                                rx_gb_24h=round(r["rx"] / 1000, 4), tx_gb_24h=round(r["tx"] / 1000, 4),
                                rx_pico_24h=r["prx"], tx_pico_24h=r["ptx"], ultimo=r["ult"])
    return res


# ---------------------------------------------------------------- servicos do Windows (v3.8, agente 1.5)
RE_SERVICO = re.compile(r"^[A-Za-z0-9_.$\- ]{1,80}$")   # nome do servico; sem curingas (* ? [ ]) nem barras
AGENTE_SERVICOS = "1.5"
AGENTE_DESINSTALAR = "1.6"   # v3.14: desinstalar programa negado pelo painel
AGENTE_ACOES_PC = "1.8"      # v3.16: renomear o PC e reinicio agendado do PC
# v3.16: pc_comandos.servico guarda o nome novo (renomear) ou a hora marcada (reiniciar_pc, "AAAA-MM-DD HH:MM:SS");
# versao guarda o nome antigo (renomear). Esses dois pedidos nao expiram: ficam ate o PC buscar ou ate cancelar.
TIPOS_ACAO_PC = ("renomear", "reiniciar_pc")
# nome de computador do Windows: 1 a 15 letras, numeros ou hifen, sem comecar/terminar com hifen, nao so numeros
RE_NOME_WINDOWS = re.compile(r"^(?!\d+$)(?!-)[A-Za-z0-9-]{1,15}(?<!-)$")
ANTECEDENCIA_REINICIO_MIN = 20   # entrega o reinicio ao PC so perto da hora (cancelar ainda funciona antes); 15 + 5
PRAZO_REINICIO_MIN = 45          # passou isso da hora marcada (entregue) sem resultado: "sem resposta"
PRAZO_ENTREGA_MIN = 60     # pedido que o PC nao buscou em 1 h expira
PRAZO_RESULTADO_MIN = 30   # buscou e nao devolveu o resultado em 30 min: "sem resposta"
NOMES_STATUS = {"Running": "rodando", "Stopped": "parado", "StartPending": "iniciando", "StopPending": "parando",
                "Paused": "pausado", "PausePending": "pausando", "ContinuePending": "retomando",
                "NaoExiste": "nao existe neste PC"}


def versao_ao_menos(v, minimo):
    try:
        return tuple(int(x) for x in str(v).split(".")) >= tuple(int(x) for x in minimo.split("."))
    except ValueError:
        return False


def nome_servico(s):
    s = str(s or "").strip()
    if not RE_SERVICO.match(s) or not s.strip(" .-"):
        raise ValueError("Nome de servico invalido: use o nome do servico (coluna Nome do services.msc, ex. Spooler "
                         "ou MSSQL$SQLEXPRESS), sem * ? [ ] / \\.")
    return s


def validar_servicos(s):
    """Situacao dos servicos da lista (agente 1.5). None = agente que nao manda servicos."""
    if isinstance(s, dict):
        s = [s]
    if not isinstance(s, list):
        return None
    r = {}
    for x in s[:200]:
        if not isinstance(x, dict):
            continue
        nome = _txt(x.get("nome"), 80)
        if RE_SERVICO.match(nome):
            r[nome.lower()] = dict(nome=nome, exibicao=_txt(x.get("exibicao"), 200),
                                   status=_txt(x.get("status"), 20) or "?", inicio=_txt(x.get("inicio"), 20))
    return list(r.values())


def validar_resultados(d):
    """Resultado dos pedidos que o agente executou: [{id, ok, mensagem}]."""
    s = d.get("comandos_resultado") if isinstance(d, dict) else None
    if isinstance(s, dict):
        s = [s]
    r = []
    for x in s if isinstance(s, list) else []:
        if isinstance(x, dict) and str(x.get("id", "")).isdigit():
            r.append(dict(id=int(x["id"]), ok=x.get("ok") is True, mensagem=_txt(x.get("mensagem"), 300)))
    return r[:50]


def servicos_do_pc(db, inv_id):
    """Lista que vale para o PC: a de todos os PCs mais a so dele."""
    return [r["nome"] for r in db.q("SELECT MIN(nome) nome FROM servicos_lista WHERE inv_id IN (0, ?) "
                                    "GROUP BY nome ORDER BY nome", (inv_id,))]


def gravar_servicos(db, inv_id, lista, ts=None):
    """Situacao atual de cada servico; mudanca de situacao vai para a auditoria (categoria servicos)."""
    ts = ts or agora()
    with db.lock:
        con = db.con
        try:
            con.execute("BEGIN")
            antes = {r[0].lower(): r for r in con.execute(
                "SELECT nome, status FROM pc_servicos WHERE inv_id=?", (inv_id,)).fetchall()}
            for s in lista:
                a = antes.pop(s["nome"].lower(), None)
                if a is None:
                    con.execute("INSERT INTO pc_servicos (inv_id, nome, exibicao, status, inicio, desde, atualizado) "
                                "VALUES (?,?,?,?,?,?,?)", (inv_id, s["nome"], s["exibicao"], s["status"],
                                                           s["inicio"], ts, ts))
                    continue
                mudou = a[1] != s["status"]
                con.execute("UPDATE pc_servicos SET nome=?, exibicao=?, status=?, inicio=?, atualizado=?"
                            + (", desde=?" if mudou else "") + " WHERE inv_id=? AND nome=?",
                            (s["nome"], s["exibicao"], s["status"], s["inicio"], ts) + ((ts,) if mudou else ())
                            + (inv_id, s["nome"]))
                if mudou:
                    con.execute("INSERT INTO pc_auditoria (inv_id, ts, categoria, campo, antes, depois) "
                                "VALUES (?,?,?,?,?,?)", (inv_id, ts, "servicos", f"Servico {s['nome']}",
                                                         NOMES_STATUS.get(a[1], a[1]),
                                                         NOMES_STATUS.get(s["status"], s["status"])))
            for k, a in antes.items():   # saiu da lista
                con.execute("DELETE FROM pc_servicos WHERE inv_id=? AND nome=?", (inv_id, a[0]))
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise


def vencer_comandos(db):
    agora_dt = datetime.now()
    db.x("UPDATE pc_comandos SET situacao='expirado', concluido_em=?, mensagem='o PC nao buscou o pedido em 1 h "
         "(desligado, sem rede ou agente parado); nada foi feito' WHERE situacao='pendente' AND pedido_em < ? "
         "AND tipo NOT IN ('renomear', 'reiniciar_pc')",
         (agora(), (agora_dt - timedelta(minutes=PRAZO_ENTREGA_MIN)).strftime(FMT)))
    db.x("UPDATE pc_comandos SET situacao='sem_resposta', mensagem='o agente pegou o pedido e nao devolveu o "
         "resultado em 30 min (veja o agente.log no PC)' WHERE situacao='entregue' AND entregue_em < ? "
         "AND tipo<>'reiniciar_pc'",
         ((agora_dt - timedelta(minutes=PRAZO_RESULTADO_MIN)).strftime(FMT),))
    db.x("UPDATE pc_comandos SET situacao='sem_resposta', mensagem='passou da hora marcada e o agente nao confirmou "
         "o reinicio (veja o agente.log no PC)' WHERE situacao='entregue' AND tipo='reiniciar_pc' AND servico < ?",
         ((agora_dt - timedelta(minutes=PRAZO_REINICIO_MIN)).strftime(FMT),))


def gravar_resultados(db, inv_id, resultados):
    for x in resultados:
        c = db.q("SELECT * FROM pc_comandos WHERE id=? AND inv_id=? AND situacao IN ('entregue', 'sem_resposta')",
                 (x["id"], inv_id))
        if not c:
            continue   # repetido ou de outro PC: ignora
        c = c[0]
        sit = "ok" if x["ok"] else "erro"
        des = c["tipo"] == "desinstalar_programa"
        acao = c["tipo"] in TIPOS_ACAO_PC
        db.x("UPDATE pc_comandos SET situacao=?, concluido_em=?, mensagem=? WHERE id=?",
             (sit, agora(), x["mensagem"] or (("desinstalado" if des else "feito" if acao else "reiniciado")
                                              if x["ok"] else "erro sem mensagem"), c["id"]))
        db.x("INSERT INTO pc_auditoria (inv_id, ts, categoria, campo, antes, depois) VALUES (?,?,?,?,?,?)",
             (inv_id, agora(), *categoria_campo_pedido(c),
              f"pedido por {c['pedido_por'] or '?'} ({c['pedido_ip']}) em {c['pedido_em']}",
              ("ok: " if x["ok"] else "ERRO: ") + (x["mensagem"] or "")))
        if acao:
            log.info("PC: %s em %s (pedido %d): %s %s", categoria_campo_pedido(c)[1], c["hostname"], c["id"], sit,
                     x["mensagem"])
        elif des:
            log.info("Programa: desinstalacao de %s em %s (pedido %d): %s %s", nome_versao(c["servico"], c["versao"]),
                     c["hostname"], c["id"], sit, x["mensagem"])
        else:
            log.info("Servico: reinicio de %s em %s (pedido %d): %s %s", c["servico"], c["hostname"], c["id"],
                     sit, x["mensagem"])


def categoria_campo_pedido(c):
    """(categoria, campo) da Auditoria para um pedido do painel."""
    if c["tipo"] == "desinstalar_programa":
        return "programas", f"Desinstalacao de {nome_versao(c['servico'], c['versao'])}"
    if c["tipo"] == "renomear":
        return "identificacao", f"Renomear o PC de {c['versao'] or '?'} para {c['servico']}"
    if c["tipo"] == "reiniciar_pc":
        return "sistema", f"Reinicio do PC marcado para {dh_br(c['servico'])}"
    return "servicos", f"Reinicio do servico {c['servico']}"


def dh_br(ts):
    """'2026-12-11 22:30:00' -> '11/12/2026 22:30'."""
    try:
        return datetime.strptime(ts, FMT).strftime("%d/%m/%Y %H:%M")
    except (TypeError, ValueError):
        return str(ts or "")


def nome_versao(nome, versao):
    """'Programa 1.0' sem repetir a versao quando ela ja esta no nome (comum no Windows)."""
    nome, versao = str(nome or ""), str(versao or "")
    return nome if not versao or nome.lower().endswith(versao.lower()) else f"{nome} {versao}"


def bloqueio_desinstalar(estado, escopo, remover, agente_versao):
    """v3.14: '' = o painel pode pedir para desinstalar; senao o motivo (aparece no botao desligado)."""
    if estado != "negado":
        return "so programa negado neste PC pode ser desinstalado pelo painel"
    if not versao_ao_menos(agente_versao, AGENTE_DESINSTALAR):
        return (f"o agente deste PC e o {agente_versao or '?'}: desinstalar precisa do agente {AGENTE_DESINSTALAR} "
                "(ele se atualiza sozinho)")
    if escopo == "usuario":
        return "instalado so para um usuario: precisa desinstalar no PC"
    if not remover:
        return "nao desinstala sozinho (o desinstalador abre janela): precisa desinstalar no PC"
    return ""


def _app_do_pc(db, inv_id, nome, versao):
    """Linha do pc_apps (ultima lista do agente) com o estado de hoje naquele PC; None se nao esta instalado."""
    a = db.q("SELECT nome, versao, fabricante, escopo, remover, base FROM pc_apps WHERE inv_id=? AND chave=?",
             (inv_id, (str(nome) + "|" + str(versao)).lower()))
    if not a:
        return None
    a = a[0]
    with db.lock:
        est = _estado_programa(db.con, inv_id, a["base"], a["fabricante"])
    a["estado"] = {1: "permitido", 0: "negado", 2: "aguardando"}[est]
    return a


def pedidos_desinstalar(db, inv_id=None):
    """{(inv_id, nome, versao) em minusculas: situacao} dos pedidos de desinstalacao ainda em andamento."""
    f, a = (" AND inv_id=?", (inv_id,)) if inv_id else ("", ())
    return {(r["inv_id"], r["servico"].lower(), r["versao"].lower()): r["situacao"] for r in db.q(
        "SELECT inv_id, servico, versao, situacao FROM pc_comandos WHERE tipo='desinstalar_programa' "
        "AND situacao IN ('pendente', 'entregue')" + f, a)}


def pedir_desinstalacao(db, inv_id, nome, versao, usuario, ip):
    """v3.14: cria o pedido de desinstalar um programa NEGADO neste PC. ValueError com o motivo quando nao pode."""
    pc = db.q("SELECT hostname, dados FROM inventario WHERE id=?", (inv_id,))
    if not pc:
        raise LookupError("PC nao encontrado")
    nome, versao = _txt(nome, 200), _txt(versao, 80)
    if not nome:
        raise ValueError("Informe o programa.")
    vencer_comandos(db)
    a = _app_do_pc(db, inv_id, nome, versao)
    if a is None:
        raise ValueError(f"{nome_versao(nome, versao)} nao esta instalado neste PC (pela ultima lista que o agente mandou).")
    ver = json.loads(pc[0]["dados"] or "{}").get("agente_versao")
    motivo = bloqueio_desinstalar(a["estado"], a["escopo"], a["remover"], ver)
    if motivo:
        raise ValueError(f"{nome_versao(a['nome'], a['versao'])}: {motivo}.")
    if (inv_id, a["nome"].lower(), a["versao"].lower()) in pedidos_desinstalar(db, inv_id):
        raise ValueError(f"Ja existe um pedido para desinstalar {nome_versao(a['nome'], a['versao'])} aguardando este PC.")
    cid = db.x("INSERT INTO pc_comandos (inv_id, hostname, tipo, servico, versao, pedido_em, pedido_por, pedido_ip, "
               "situacao) VALUES (?,?,?,?,?,?,?,?,'pendente')", (inv_id, pc[0]["hostname"], "desinstalar_programa",
                                                                 a["nome"], a["versao"], agora(), usuario, ip))
    log.info("Programa: desinstalacao de %s em %s pedida por %s (%s), pedido %d", nome_versao(a["nome"], a["versao"]),
             pc[0]["hostname"], usuario or "?", ip, cid)
    return cid


def entregar_comandos(db, inv_id):
    """Pedidos pendentes deste PC; marca como entregues (nunca entrega duas vezes). Reinicio: so se o servico
    ainda esta na lista. Desinstalar (v3.14): so se o programa continua instalado e NEGADO neste PC, e um por
    vez (a tarefa do agente tem limite de 10 min); os outros ficam para a proxima ida do agente."""
    vencer_comandos(db)
    lista = {n.lower() for n in servicos_do_pc(db, inv_id)}
    r, desinstalar = [], False
    for c in db.q("SELECT id, tipo, servico, versao FROM pc_comandos WHERE inv_id=? AND situacao='pendente' "
                  "ORDER BY id", (inv_id,)):
        if c["tipo"] == "renomear":   # v3.16
            item = dict(id=c["id"], tipo=c["tipo"], nome=c["servico"])
        elif c["tipo"] == "reiniciar_pc":   # v3.16: so perto da hora (ate la da para cancelar); o agente guarda a hora
            if c["servico"] > (datetime.now() + timedelta(minutes=ANTECEDENCIA_REINICIO_MIN)).strftime(FMT):
                continue
            item = dict(id=c["id"], tipo=c["tipo"], quando=c["servico"])
        elif c["tipo"] == "desinstalar_programa":
            a = _app_do_pc(db, inv_id, c["servico"], c["versao"])
            motivo = ("o programa saiu do PC antes do agente buscar o pedido" if a is None else
                      f"o programa deixou de ser negado neste PC (hoje: {a['estado']}) antes do agente buscar o "
                      "pedido" if a["estado"] != "negado" else "")
            if motivo:
                db.x("UPDATE pc_comandos SET situacao='cancelado', concluido_em=?, mensagem=? WHERE id=?",
                     (agora(), motivo + "; nada foi feito", c["id"]))
                continue
            if desinstalar:
                continue
            desinstalar = True
            item = dict(id=c["id"], tipo=c["tipo"], nome=c["servico"], versao=c["versao"])
        else:
            if c["servico"].lower() not in lista:
                db.x("UPDATE pc_comandos SET situacao='cancelado', concluido_em=?, mensagem='o servico saiu da lista "
                     "antes do PC buscar o pedido; nada foi feito' WHERE id=?", (agora(), c["id"]))
                continue
            item = dict(id=c["id"], tipo=c["tipo"], servico=c["servico"])
        db.x("UPDATE pc_comandos SET situacao='entregue', entregue_em=? WHERE id=? AND situacao='pendente'",
             (agora(), c["id"]))
        r.append(item)
    return r


def pedir_reinicio(db, inv_id, servico, usuario, ip):
    """Cria o pedido. ValueError com o motivo quando nao pode."""
    pc = db.q("SELECT hostname, dados FROM inventario WHERE id=?", (inv_id,))
    if not pc:
        raise LookupError("PC nao encontrado")
    servico = nome_servico(servico)
    if servico.lower() not in {n.lower() for n in servicos_do_pc(db, inv_id)}:
        raise ValueError(f"{servico} nao esta na lista de servicos monitorados deste PC.")
    ver = json.loads(pc[0]["dados"] or "{}").get("agente_versao")
    if not versao_ao_menos(ver, AGENTE_SERVICOS):
        raise ValueError(f"O agente deste PC e o {ver or '?'}: o reinicio remoto precisa do agente {AGENTE_SERVICOS}.")
    vencer_comandos(db)
    if db.q("SELECT 1 FROM pc_comandos WHERE inv_id=? AND servico=? COLLATE NOCASE AND situacao IN "
            "('pendente', 'entregue')", (inv_id, servico)):
        raise ValueError(f"Ja existe um pedido de reinicio de {servico} aguardando este PC.")
    cid = db.x("INSERT INTO pc_comandos (inv_id, hostname, tipo, servico, pedido_em, pedido_por, pedido_ip, situacao) "
               "VALUES (?,?,?,?,?,?,?,'pendente')", (inv_id, pc[0]["hostname"], "reiniciar", servico, agora(),
                                                     usuario, ip))
    log.info("Servico: reinicio de %s em %s pedido por %s (%s), pedido %d", servico, pc[0]["hostname"],
             usuario or "?", ip, cid)
    return cid


def _pc_para_acao(db, inv_id):
    """v3.16: PC do inventario com agente que sabe renomear/reiniciar. LookupError / ValueError com o motivo."""
    pc = db.q("SELECT hostname, dados FROM inventario WHERE id=?", (inv_id,))
    if not pc:
        raise LookupError("PC nao encontrado")
    ver = json.loads(pc[0]["dados"] or "{}").get("agente_versao")
    if not versao_ao_menos(ver, AGENTE_ACOES_PC):
        raise ValueError(f"O agente deste PC e o {ver or '?'}: renomear e reiniciar pelo painel precisam do agente "
                         f"{AGENTE_ACOES_PC} (ele se atualiza sozinho).")
    vencer_comandos(db)
    return pc[0]["hostname"]


def pedir_renomear(db, inv_id, novo, usuario, ip):
    """v3.16: pedido para renomear o PC. O nome so vale depois de reiniciar (o agente nao reinicia sozinho)."""
    host = _pc_para_acao(db, inv_id)
    novo = str(novo or "").strip().upper()
    if not RE_NOME_WINDOWS.match(novo):
        raise ValueError("Nome invalido: de 1 a 15 caracteres, so letras, numeros e hifen (sem comecar ou terminar "
                         "com hifen) e nao pode ser so numeros.")
    if novo == (host or "").upper():
        raise ValueError(f"O PC ja se chama {host}.")
    outro = db.q("SELECT hostname FROM inventario WHERE UPPER(hostname)=? AND id<>?", (novo, inv_id))
    if outro:
        raise ValueError(f"Ja existe um PC chamado {outro[0]['hostname']} no inventario.")
    if db.q("SELECT 1 FROM pc_comandos WHERE tipo='renomear' AND servico=? AND situacao IN ('pendente', 'entregue')",
            (novo,)):
        raise ValueError(f"Outro PC ja tem um pedido para virar {novo}.")
    if db.q("SELECT 1 FROM pc_comandos WHERE inv_id=? AND tipo='renomear' AND situacao IN ('pendente', 'entregue')",
            (inv_id,)):
        raise ValueError("Ja existe um pedido para renomear este PC: cancele ou espere o resultado.")
    cid = db.x("INSERT INTO pc_comandos (inv_id, hostname, tipo, servico, versao, pedido_em, pedido_por, pedido_ip, "
               "situacao) VALUES (?,?,'renomear',?,?,?,?,?,'pendente')", (inv_id, host, novo, host, agora(), usuario, ip))
    log.info("PC: renomear %s para %s pedido por %s (%s), pedido %d", host, novo, usuario or "?", ip, cid)
    return cid


def pedir_reinicio_pc(db, inv_id, quando, usuario, ip):
    """v3.16: reinicio do PC na hora marcada ('agora' ou 'AAAA-MM-DDTHH:MM'). Na hora o usuario recebe o aviso do
    Windows e o PC reinicia 10 min depois. PC desligado na hora: vale quando ligar (se ele ligou depois da hora,
    conta como feito, sem reiniciar de novo)."""
    host = _pc_para_acao(db, inv_id)
    q = str(quando or "").strip()
    if q.lower() == "agora":
        dt = datetime.now().replace(microsecond=0)
    else:
        try:
            dt = datetime.strptime(q.replace("T", " ")[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            raise ValueError("Informe a data e a hora do reinicio.")
        if dt < datetime.now() - timedelta(minutes=1):
            raise ValueError("A hora marcada ja passou: escolha uma hora futura ou 'agora'.")
        if dt > datetime.now() + timedelta(days=30):
            raise ValueError("No maximo 30 dias para frente.")
    if db.q("SELECT 1 FROM pc_comandos WHERE inv_id=? AND tipo='reiniciar_pc' AND situacao IN ('pendente', 'entregue')",
            (inv_id,)):
        raise ValueError("Ja existe um reinicio marcado para este PC: cancele ou espere o resultado.")
    ts = dt.strftime(FMT)
    cid = db.x("INSERT INTO pc_comandos (inv_id, hostname, tipo, servico, pedido_em, pedido_por, pedido_ip, situacao) "
               "VALUES (?,?,'reiniciar_pc',?,?,?,?,'pendente')", (inv_id, host, ts, agora(), usuario, ip))
    log.info("PC: reinicio de %s marcado para %s por %s (%s), pedido %d", host, ts, usuario or "?", ip, cid)
    return cid


def cancelar_pedido(db, inv_id, cid, usuario, ip):
    """v3.16: cancela renomear/reiniciar que o PC ainda nao buscou. Fica na Auditoria."""
    c = db.q("SELECT * FROM pc_comandos WHERE id=? AND inv_id=?", (cid, inv_id))
    if not c:
        raise LookupError("Pedido nao encontrado")
    c = c[0]
    if c["tipo"] not in TIPOS_ACAO_PC:
        raise ValueError("So da para cancelar pedido de renomear ou de reiniciar o PC.")
    if c["situacao"] != "pendente":
        raise ValueError("O PC ja buscou este pedido: nao da mais para cancelar pelo painel.")
    msg = f"cancelado por {usuario or '?'} ({ip}); nada foi feito"
    db.x("UPDATE pc_comandos SET situacao='cancelado', concluido_em=?, mensagem=? WHERE id=? AND situacao='pendente'",
         (agora(), msg, cid))
    db.x("INSERT INTO pc_auditoria (inv_id, ts, categoria, campo, antes, depois) VALUES (?,?,?,?,?,?)",
         (inv_id, agora(), *categoria_campo_pedido(c),
          f"pedido por {c['pedido_por'] or '?'} ({c['pedido_ip']}) em {c['pedido_em']}", "CANCELADO: " + msg))
    log.info("PC: pedido %d (%s) de %s cancelado por %s (%s)", cid, c["tipo"], c["hostname"], usuario or "?", ip)


def dados_servicos(db):
    """Cadastro: listas (todos os PCs e por PC) e os ultimos pedidos de reinicio."""
    vencer_comandos(db)
    lista = db.q("SELECT s.inv_id, s.nome, s.criado_em, i.hostname FROM servicos_lista s "
                 "LEFT JOIN inventario i ON i.id=s.inv_id ORDER BY s.inv_id<>0, i.hostname COLLATE NOCASE, s.nome")
    parados = db.q("SELECT s.nome, COUNT(*) n FROM pc_servicos s WHERE s.status<>'Running' AND s.status<>'NaoExiste' "
                   "AND s.inicio='Automatic' GROUP BY s.nome")
    cmds = db.q("SELECT * FROM pc_comandos WHERE tipo='reiniciar' ORDER BY id DESC LIMIT 200")
    return dict(lista=lista, parados={r["nome"].lower(): r["n"] for r in parados}, comandos=cmds)


def servicos_parados(db):
    """Por PC: servicos de inicio automatico que nao estao rodando."""
    r = {}
    for s in db.q("SELECT inv_id, nome, exibicao, status FROM pc_servicos WHERE status<>'Running' "
                  "AND status<>'NaoExiste' AND inicio='Automatic' ORDER BY nome"):
        r.setdefault(s["inv_id"], []).append(dict(nome=s["nome"], exibicao=s["exibicao"], status=s["status"]))
    return r


def dados_saude(db, cfg):
    agora_dt = datetime.now()
    vols = {}
    for v in db.q("SELECT * FROM pc_volumes ORDER BY letra"):
        vols.setdefault(v["inv_id"], []).append(v)
    corte = (agora_dt - timedelta(hours=1)).strftime(FMT)
    media1h = {r["inv_id"]: r["m"] for r in db.q("SELECT inv_id, AVG(ram_pct) m FROM pc_metricas WHERE ts >= ? "
                                                  "AND ram_pct IS NOT NULL GROUP BY inv_id", (corte,))}
    itens = [_item_saude(r, vols.get(r["id"], []), media1h, cfg, agora_dt) for r in _linhas_saude(db)]
    rede = rede_resumo(db)
    parados = servicos_parados(db)
    np_, ag_ = nao_permitidos(db), nao_permitidos(db, estado=2)
    for x in itens:
        x["rede"] = rede.get(x["id"])
        x["servicos_parados"] = parados.get(x["id"], [])
        lst = np_.get(x["id"], [])
        x["nao_permitidos"] = len(lst)
        x["nao_permitidos_nomes"] = [p["nome"] for p in lst[:8]]
        lst = ag_.get(x["id"], [])   # v3.13: aguardando definicao (nao conta como negado)
        x["aguardando"] = len(lst)
        x["aguardando_nomes"] = [p["nome"] for p in lst[:8]]
    itens.sort(key=lambda x: (-NIVEIS[x["nivel"]], -max((v["pct"] for v in x["volumes"]), default=0),
                              (x["hostname"] or "").lower()))
    todos_vols = [v for x in itens for v in x["volumes"]]
    resumo = dict(
        pcs=len(itens), monitorados=sum(1 for x in itens if x["ram"] is not None or x["volumes"]),
        criticos=sum(1 for x in itens if any(v["nivel"] == "critico" for v in x["volumes"])),
        atencao=sum(1 for x in itens if any(v["nivel"] == "atencao" for v in x["volumes"])
                    and not any(v["nivel"] == "critico" for v in x["volumes"])),
        ram_alta=sum(1 for x in itens if x["ram"] and x["ram"]["nivel"] != "ok"),
        processos=sum(1 for x in itens if any(p["excessivo"] for p in x["processos"])),
        sem_dados=sum(1 for x in itens if x["nivel"] == "sem_dados"),
        servicos=sum(1 for x in itens if x["servicos_parados"]),
        nao_permitidos=sum(1 for x in itens if x["nao_permitidos"]),
        aguardando=sum(1 for x in itens if x["aguardando"]),
        total_gb=round(sum(v["total_gb"] for v in todos_vols), 1),
        livre_gb=round(sum(v["livre_gb"] for v in todos_vols), 1))
    resumo["precisam_atencao"] = sum(1 for x in itens if x["nivel"] in ("critico", "atencao"))
    semana = (agora_dt - timedelta(days=7)).strftime(FMT)
    eventos = db.q("SELECT e.ts, e.tipo, e.nome, e.versao_antes, e.versao, e.fabricante, e.nao_permitido, e.inv_id, "
                   "i.hostname FROM pc_apps_eventos e "
                   "JOIN inventario i ON i.id=e.inv_id WHERE e.ts >= ? ORDER BY e.ts DESC, e.id DESC LIMIT 200",
                   (semana,))
    hoje = regra_hoje(db)
    for e in eventos:
        e["situacao_hoje"] = situacao_hoje(hoje, e)
    return dict(itens=itens, resumo=resumo, limites=_limites(cfg), eventos_apps=eventos)


def _tendencia(pontos):
    """Minimos quadrados (dia, GB usados) -> GB por dia. None com menos de 7 dias de dados."""
    if len(pontos) < 7:
        return None
    xs = [(date.fromisoformat(d) - date.fromisoformat(pontos[0][0])).days for d, _ in pontos]
    if xs[-1] < 6:
        return None
    ys = [y for _, y in pontos]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else None


def dados_saude_pc(db, cfg, inv_id, qs):
    linhas = _linhas_saude(db, "WHERE i.id=?", (inv_id,))
    if not linhas:
        return None
    agora_dt = datetime.now()
    vols = db.q("SELECT * FROM pc_volumes WHERE inv_id=? ORDER BY letra", (inv_id,))
    corte = (agora_dt - timedelta(hours=1)).strftime(FMT)
    m1 = db.q("SELECT AVG(ram_pct) m FROM pc_metricas WHERE inv_id=? AND ts >= ? AND ram_pct IS NOT NULL",
              (inv_id, corte))
    it = _item_saude(linhas[0], vols, {inv_id: m1[0]["m"]} if m1 and m1[0]["m"] is not None else {}, cfg, agora_dt)
    try:
        dias = min(3650, max(7, int((qs.get("dias") or ["90"])[0])))
    except ValueError:
        dias = 90
    ini = (date.today() - timedelta(days=dias - 1)).isoformat()
    hist = {}
    for r in db.q("SELECT letra, dia, total_gb, usado_gb, usado_max_gb FROM pc_volumes_dia WHERE inv_id=? AND dia >= ? "
                  "ORDER BY dia", (inv_id, ini)):
        hist.setdefault(r["letra"], []).append(dict(dia=r["dia"], total=r["total_gb"], usado=r["usado_gb"],
                                                    max=r["usado_max_gb"]))
    ini30 = (date.today() - timedelta(days=29)).isoformat()
    for v in it["volumes"]:
        pts = [(r["dia"], r["usado_gb"]) for r in db.q(
            "SELECT dia, usado_gb FROM pc_volumes_dia WHERE inv_id=? AND letra=? AND dia >= ? ORDER BY dia",
            (inv_id, v["letra"], ini30))]
        gb_dia = _tendencia(pts)
        v["cresce_gb_dia"] = round(gb_dia, 3) if gb_dia is not None else None
        v["dias_para_encher"] = int(v["livre_gb"] / gb_dia) if gb_dia and gb_dia > 0.01 else None
        v["dias_medidos"] = len(pts)
    try:
        horas = min(24 * 30, max(1, int((qs.get("horas") or ["24"])[0])))
    except ValueError:
        horas = 24
    ini_ram = (agora_dt - timedelta(hours=horas)).strftime(FMT)
    serie = db.q("SELECT ts, ram_pct, disco_pct FROM pc_metricas WHERE inv_id=? AND ts >= ? ORDER BY ts",
                 (inv_id, ini_ram))
    ram_dia = [dict(dia=r["dia"], media=round(r["soma"] / r["n"], 1), max=r["max_pct"]) for r in db.q(
        "SELECT dia, soma, n, max_pct FROM pc_ram_dia WHERE inv_id=? AND dia >= ? ORDER BY dia", (inv_id, ini))]
    it["rede"] = rede_resumo(db, inv_id).get(inv_id)
    rede_serie = [dict(ts=r["ts"], rx=_mbps(r["rx_mb"], r["seg"]), tx=_mbps(r["tx_mb"], r["seg"]), rx_pico=r["rx_pico"],
                       tx_pico=r["tx_pico"]) for r in db.q(
        "SELECT ts, seg, rx_mb, tx_mb, rx_pico, tx_pico FROM pc_rede WHERE inv_id=? AND ts >= ? ORDER BY ts", (inv_id, ini_ram))]
    rede_dia = [dict(dia=r["dia"], rx_gb=round(r["rx_mb"] / 1000, 4), tx_gb=round(r["tx_mb"] / 1000, 4),
                     rx_media=_mbps(r["rx_mb"], r["seg"]), tx_media=_mbps(r["tx_mb"], r["seg"]), rx_pico=r["rx_pico"],
                     tx_pico=r["tx_pico"]) for r in db.q(
        "SELECT * FROM pc_rede_dia WHERE inv_id=? AND dia >= ? ORDER BY dia", (inv_id, ini))]
    setor = setor_do_pc((db.q("SELECT hostname FROM inventario WHERE id=?", (inv_id,)) or [{}])[0].get("hostname"))
    apps = db.q("SELECT a.nome, a.versao, a.fabricante, a.instalado_em, a.escopo, a.remover, a.visto_desde, "
                "p.id programa_id, "
                "COALESCE(p.permitido, 0) geral, COALESCE(p.aguardando, 1) aguardando, (SELECT x.permitido FROM programas_pc x WHERE x.inv_id=a.inv_id "
                "AND x.programa_id=p.id) excecao, (SELECT s.permitido FROM programas_setor s WHERE s.setor=? "
                "AND s.programa_id=p.id) excecao_setor FROM pc_apps a LEFT JOIN programas p ON p.base=a.base "
                "AND p.fabricante=a.fabricante WHERE a.inv_id=? ORDER BY a.nome COLLATE NOCASE", (setor, inv_id))
    ped = pedidos_desinstalar(db, inv_id)
    for a in apps:   # excecao (do PC) e excecao_setor: None = sem excecao; vale PC, senao setor, senao regra geral
        a["geral"] = bool(a["geral"])
        a["excecao"] = None if a["excecao"] is None else bool(a["excecao"])
        a["excecao_setor"] = None if a["excecao_setor"] is None else bool(a["excecao_setor"])
        a["so_neste"] = a["excecao"] is True   # painel da v3.12
        a["aguardando"] = bool(a["aguardando"])
        a["regra"] = _regra_geral(a["geral"], a["aguardando"])
        e = a["excecao"] if a["excecao"] is not None else a["excecao_setor"]
        a["estado"] = a["regra"] if e is None else "permitido" if e else "negado"
        a["permitido"] = a["estado"] == "permitido"
        # v3.14: '' = pode pedir para desinstalar; senao o motivo. pedido: pendente/entregue (em andamento)
        a["desinstalar"] = bloqueio_desinstalar(a["estado"], a["escopo"], a["remover"], it.get("agente_versao"))
        a["pedido"] = ped.get((inv_id, a["nome"].lower(), a["versao"].lower()))
    eventos = db.q("SELECT ts, tipo, nome, versao_antes, versao, fabricante, nao_permitido, inv_id FROM pc_apps_eventos "
                   "WHERE inv_id=? ORDER BY ts DESC, id DESC LIMIT 500", (inv_id,))
    hoje = regra_hoje(db)
    for e in eventos:
        e["situacao_hoje"] = situacao_hoje(hoje, e)
    dados = json.loads(linhas[0]["dados"])
    it.update(rede_serie=rede_serie, rede_dia=rede_dia,
              placa_rede=(json.loads(linhas[0]["mon"]) or {}).get("placa_rede") if linhas[0].get("mon") else None)
    vencer_comandos(db)
    it.update(servicos=db.q("SELECT nome, exibicao, status, inicio, desde, atualizado FROM pc_servicos WHERE inv_id=? "
                            "ORDER BY nome", (inv_id,)),
              servicos_lista=db.q("SELECT inv_id, nome FROM servicos_lista WHERE inv_id IN (0, ?) ORDER BY nome",
                                  (inv_id,)),
              comandos=db.q("SELECT * FROM pc_comandos WHERE inv_id=? ORDER BY id DESC LIMIT 30", (inv_id,)),
              agente_servicos=versao_ao_menos(it.get("agente_versao"), AGENTE_SERVICOS),
              agente_acoes_pc=versao_ao_menos(it.get("agente_versao"), AGENTE_ACOES_PC))
    it.update(historico=hist, dias=dias, horas=horas, ram_serie=serie, ram_dia=ram_dia, apps=apps,
              eventos_apps=eventos, setor=setor, excecoes_pc=(exs := dados_excecoes(db, inv_id))["itens"],
              excecoes_setor=exs["setores"], limites=_limites(cfg),
              pc=dict(fabricante=dados.get("fabricante"), modelo=dados.get("modelo"), so=dados.get("so"),
                      cpu=dados.get("cpu"), ram_gb=dados.get("ram_gb"), ip=dados.get("ip")))
    return it


TIPOS_PROGRAMA = {"instalado": "Programa instalado", "removido": "Programa removido",
                  "atualizado": "Programa atualizado"}


def dados_auditoria(db, qs):
    """Historico de alteracoes (pc_auditoria) junto com instalacao/remocao/atualizacao de programas
    (pc_apps_eventos, que ja existia: nada gravado duas vezes). Mais novo primeiro."""
    g = lambda k, padrao="": (qs.get(k) or [padrao])[0]
    try:
        dias = min(3650, max(1, int(g("dias", "30"))))
    except ValueError:
        dias = 30
    iid, cat, q = g("id"), g("categoria"), g("q").strip().lower()
    ini = (datetime.now() - timedelta(days=dias)).strftime(FMT)
    base = (" JOIN inventario i ON i.id={t}.inv_id LEFT JOIN hosts h ON h.id=i.host_id "
            "LEFT JOIN filiais f ON f.id=h.filial_id WHERE {t}.ts >= ?")
    f_pc, a_pc = (" AND {t}.inv_id=?", [int(iid)]) if iid.isdigit() else ("", [])
    itens = []
    if cat in ("", "identificacao", "sistema", "hardware", "rede", "servicos", "programas"):
        sql = ("SELECT a.id, a.ts, a.inv_id, a.categoria, a.campo, a.antes, a.depois, i.hostname, f.nome filial "
               "FROM pc_auditoria a" + base.format(t="a") + f_pc.format(t="a") + (" AND a.categoria=?" if cat else "")
               + " ORDER BY a.ts DESC, a.id DESC LIMIT 20000")
        itens += db.q(sql, [ini] + a_pc + ([cat] if cat else []))
    if cat in ("", "programas"):
        sql = ("SELECT e.id, e.ts, e.inv_id, e.tipo, e.nome, e.versao_antes, e.versao, e.fabricante, e.nao_permitido, "
               "i.hostname, f.nome filial "
               "FROM pc_apps_eventos e" + base.format(t="e") + f_pc.format(t="e") + " ORDER BY e.ts DESC, e.id DESC LIMIT 20000")
        hoje = regra_hoje(db)
        for r in db.q(sql, [ini] + a_pc):
            nome = r["nome"]
            antes = f"{nome} {r['versao_antes']}".strip() if r["tipo"] != "instalado" else ""
            depois = f"{nome} {r['versao']}".strip() if r["tipo"] != "removido" else ""
            itens.append(dict(id=-r["id"], ts=r["ts"], inv_id=r["inv_id"], categoria="programas",
                              campo="Programa NEGADO instalado" if r["nao_permitido"] == 1
                              else "Programa AGUARDANDO DEFINICAO instalado" if r["nao_permitido"] == 2
                              else TIPOS_PROGRAMA.get(r["tipo"], r["tipo"]), antes=antes, depois=depois,
                              hostname=r["hostname"], filial=r["filial"], situacao_hoje=situacao_hoje(hoje, r)))
    if q:
        itens = [x for x in itens if q in " ".join(str(x.get(k) or "") for k in
                                                   ("hostname", "filial", "campo", "antes", "depois",
                                                    "situacao_hoje")).lower()]
    itens.sort(key=lambda x: (x["ts"], x["id"]), reverse=True)
    # contagem do periodo por categoria (para os quadros), sem o filtro de categoria e de busca
    contagem = {c: 0 for c in CATEGORIAS_AUDITORIA}
    for r in db.q("SELECT a.categoria c, COUNT(*) n FROM pc_auditoria a" + base.format(t="a") + f_pc.format(t="a")
                  + " GROUP BY a.categoria", [ini] + a_pc):
        contagem[r["c"]] = r["n"]
    contagem["programas"] = contagem.get("programas", 0) + db.q(
        "SELECT COUNT(*) n FROM pc_apps_eventos e" + base.format(t="e") + f_pc.format(t="e"), [ini] + a_pc)[0]["n"]
    return dict(itens=itens[:3000], total=len(itens), dias=dias, categorias=CATEGORIAS_AUDITORIA, contagem=contagem)


def csv_auditoria(d):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Data", "PC", "Filial", "Categoria", "Alteracao", "Antes", "Depois", "Situacao hoje"])
    for x in d["itens"]:
        w.writerow([x["ts"], x["hostname"], x["filial"] or "", x["categoria"], x["campo"], x["antes"], x["depois"],
                    x.get("situacao_hoje") or ""])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def buscar_programas(db, q):
    q = (q or "").strip()
    if len(q) < 2:
        return {"q": q, "programas": []}
    termo = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    grupos = {}
    for r in db.q("SELECT a.nome, a.versao, a.fabricante, i.id, i.hostname, f.nome filial FROM pc_apps a "
                  "JOIN inventario i ON i.id=a.inv_id LEFT JOIN hosts h ON h.id=i.host_id "
                  "LEFT JOIN filiais f ON f.id=h.filial_id WHERE a.nome LIKE ? ESCAPE '\\' OR a.fabricante LIKE ? "
                  "ESCAPE '\\' ORDER BY a.nome COLLATE NOCASE, a.versao, i.hostname COLLATE NOCASE LIMIT 5000",
                  (termo, termo)):
        g = grupos.setdefault((r["nome"], r["versao"]), dict(nome=r["nome"], versao=r["versao"],
                                                             fabricante=r["fabricante"], pcs=[]))
        g["pcs"].append(dict(id=r["id"], hostname=r["hostname"], filial=r["filial"]))
    return {"q": q, "programas": list(grupos.values())[:300]}


def csv_saude(sd):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["PC", "Usuario", "Filial", "Situacao", "Unidade", "Rotulo", "Tipo", "Total (GB)", "Usado (GB)",
                "Livre (GB)", "Ocupacao (%)", "Situacao do disco", "RAM total (GB)", "RAM em uso (%)",
                "RAM media 1h (%)", "Programas", "Download media 1h (Mbps)", "Upload media 1h (Mbps)",
                "Baixado 24h (GB)", "Enviado 24h (GB)", "Ultimo envio", "Alertas"])
    nomes = {"critico": "critico", "atencao": "atencao", "ok": "ok", "sem_dados": "sem dados"}
    for x in sd["itens"]:
        ram = x["ram"] or {}
        rd = x.get("rede") or {}
        base = [x["hostname"], nome_usuario_txt(x), x["filial"] or "(sem filial)", nomes[x["nivel"]]]
        fim = [num_br(ram["total_mb"] / 1024, 1) if ram else "", num_br(ram.get("pct"), 1),
               num_br(ram.get("media_1h"), 1), x["apps_qtd"] if x["apps_qtd"] is not None else "",
               num_br(rd.get("rx_mbps_1h"), 2), num_br(rd.get("tx_mbps_1h"), 2), num_br(rd.get("rx_gb_24h"), 3),
               num_br(rd.get("tx_gb_24h"), 3), x["mon_ts"] or x["ultimo_envio"], " | ".join(a["texto"] for a in x["alertas"])]
        for v in x["volumes"] or [None]:
            if v:
                w.writerow(base + [v["letra"], v["rotulo"], v["tipo"], num_br(v["total_gb"], 1), num_br(v["usado_gb"], 1),
                                   num_br(v["livre_gb"], 1), num_br(v["pct"], 1), nomes[v["nivel"]]] + fim)
            else:
                w.writerow(base + [""] * 8 + fim)
    return ("﻿" + buf.getvalue()).encode("utf-8")


def csv_programas(db, inv_id=None):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["PC", "Filial", "Programa", "Versao", "Fabricante", "Instalado em", "Instalado para",
                "Visto pela primeira vez"])
    sql = ("SELECT i.hostname, f.nome filial, a.* FROM pc_apps a JOIN inventario i ON i.id=a.inv_id "
           "LEFT JOIN hosts h ON h.id=i.host_id LEFT JOIN filiais f ON f.id=h.filial_id "
           + ("WHERE a.inv_id=? " if inv_id else "") + "ORDER BY i.hostname COLLATE NOCASE, a.nome COLLATE NOCASE")
    for r in db.q(sql, (inv_id,) if inv_id else ()):
        w.writerow([r["hostname"], r["filial"] or "", r["nome"], r["versao"], r["fabricante"], r["instalado_em"],
                    "todos os usuarios" if r["escopo"] == "maquina" else "um usuario", r["visto_desde"]])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def criar_handler_agente(app: App):
    class HA(BaseHTTPRequestHandler):
        server_version = f"MonitorFiliais/{VERSAO}"
        timeout = 20

        def setup(self):
            super().setup()
            self.request.do_handshake()  # na thread da conexao, para um cliente lento nao travar os outros

        def log_message(self, fmt, *args):
            log.debug("agente: " + fmt, *args)

        def _json(self, obj, codigo=200):
            corpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(codigo)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def do_GET(self):
            caminho = urlparse(self.path).path
            if caminho == "/api/agente":
                return self._json({"ok": True, "servico": "Monitor de Filiais - inventario", "versao": VERSAO})
            if caminho == "/api/agente/atualizacao":
                if not hmac.compare_digest(self.headers.get("X-Chave-Agente", ""), chave_agente(app.db)):
                    log.warning("Atualizacao do agente recusada para %s (chave errada)", self.client_address[0])
                    return self._json({"erro": "chave do agente invalida"}, 403)
                if not app.cfg.atualizar_agentes:
                    return self._json({"erro": "atualizacao automatica desligada"}, 404)
                pac = pacote_atualizacao(app, servidor_do_agente(self))
                if not pac:
                    return self._json({"erro": "agente.ps1 sem versao no servidor"}, 503)
                log.info("Atualizacao do agente: %s baixou a versao %s", self.client_address[0], pac["versao"])
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(pac["corpo"])))
                self.end_headers()
                self.wfile.write(pac["corpo"])
                return
            self._json({"erro": "nao encontrado"}, 404)

        def do_POST(self):
            if urlparse(self.path).path != "/api/agente/inventario":
                return self._json({"erro": "nao encontrado"}, 404)
            if not hmac.compare_digest(self.headers.get("X-Chave-Agente", ""), chave_agente(app.db)):
                log.warning("Inventario: envio recusado de %s (chave errada)", self.client_address[0])
                return self._json({"erro": "chave do agente invalida"}, 403)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                bruto = json.loads(self.rfile.read(min(n, 2_000_000)).decode("utf-8-sig"))
                d = validar_inventario(bruto)
                mon = validar_monitoramento(bruto)
                resultados = validar_resultados(bruto)
            except (ValueError, UnicodeDecodeError) as ex:
                return self._json({"erro": str(ex)}, 400)
            try:
                r = receber_inventario(app.db, d, self.client_address[0])
                r["intervalo_min"] = app.cfg.intervalo_metricas_min
                r["pedir_apps"] = gravar_monitoramento(app.db, r["id"], mon) if mon else False
                # v3.8: servicos (agente 1.5): situacao, resultado dos pedidos e pedidos novos
                if mon and mon.get("servicos") is not None:
                    gravar_servicos(app.db, r["id"], mon["servicos"])
                if resultados:
                    gravar_resultados(app.db, r["id"], resultados)
                r["servicos"] = servicos_do_pc(app.db, r["id"])
                # v3.14: o agente 1.6 manda sem_comandos na segunda ida da mesma execucao (a que leva o resultado):
                # pedido entregue ali nao seria executado
                r["comandos"] = (entregar_comandos(app.db, r["id"]) if r.get("acao") != "desinstalar"
                                 and versao_ao_menos(d.get("agente_versao"), AGENTE_SERVICOS)
                                 and bruto.get("sem_comandos") is not True else [])
                r["atualizacao"] = None
                pub = versao_publicada() if app.cfg.atualizar_agentes else None
                if pub and d.get("agente_versao") and d["agente_versao"] != pub and r.get("acao") != "desinstalar":
                    pac = pacote_atualizacao(app, servidor_do_agente(self))
                    if pac:
                        r["atualizacao"] = {k: pac[k] for k in ("versao", "sha256", "tamanho")}
                return self._json(r)
            except Exception:
                log.exception("Inventario: erro ao gravar envio de %s", d.get("hostname"))
                return self._json({"erro": "erro interno"}, 500)

    return HA


class ServidorAgentes(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        log.debug("agente: conexao de %s falhou: %s", client_address[0], sys.exc_info()[1])


def iniciar_servidor_agentes(app, pasta: Path):
    if not app.cfg.porta_agente:
        return None
    cert, chave = pasta / "agente_certificado.pem", pasta / "agente_chave.pem"
    try:
        if not (cert.exists() and chave.exists()):
            nomes = [socket.gethostname()] + ([app.cfg.endereco_agentes] if app.cfg.endereco_agentes else [])
            gerar_certificado(cert, chave, nomes)
            log.info("Certificado HTTPS dos agentes criado: %s", cert)
        app.impressao = impressao_certificado(cert)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        # v3.15: o Windows 7 so fala TLS 1.2 com ECDHE + AES-CBC-SHA; as cifras padrao do
        # OpenSSL 3 nao incluem essas duas. Elas entram no fim da lista: Win 8.1/10/11 continuam
        # negociando GCM. Continua so TLS 1.2 ou mais novo.
        ctx.set_ciphers("@SECLEVEL=2:ECDH+AESGCM:ECDH+CHACHA20:ECDH+AES:DHE+AES:!aNULL:!eNULL:!aDSS:!AESCCM:"
                        "ECDHE-RSA-AES256-SHA:ECDHE-RSA-AES128-SHA")
        ctx.load_cert_chain(cert, chave)
        srv = ServidorAgentes((app.cfg.web_endereco, app.cfg.porta_agente), criar_handler_agente(app))
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    except Exception:
        log.exception("Nao consegui abrir a porta %s dos agentes de inventario", app.cfg.porta_agente)
        return None
    threading.Thread(target=srv.serve_forever, daemon=True, name="agentes").start()
    log.info("Inventario: agentes enviam para https://%s:%s (certificado %s...)", socket.gethostname(),
             app.cfg.porta_agente, app.impressao[:16])
    return srv


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=f"Monitor de Filiais v{VERSAO}")
    ap.add_argument("--pasta", help="pasta do config.ini, banco e log (padrao: a pasta do programa)")
    ap.add_argument("--sem-navegador", action="store_true", help="nao abre o painel no navegador")
    ap.add_argument("--info", action="store_true", help="mostra porta/endereco do config em JSON e sai")
    args = ap.parse_args()

    pasta = Path(args.pasta) if args.pasta else PASTA_PROGRAMA
    pasta.mkdir(parents=True, exist_ok=True)

    log.setLevel(logging.INFO)
    fh = RotatingFileHandler(pasta / "monitor.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    if sys.stdout is not None:  # pythonw / tarefa agendada nao tem console
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(sh)

    try:
        cfg = Config(pasta / "config.ini")
    except Exception as ex:
        log.error("config.ini com erro: %s", ex)
        sys.exit(2)
    global JANELA_ONLINE_MIN
    JANELA_ONLINE_MIN = 2 * cfg.intervalo_metricas_min   # v3.15: PC ONLINE sem ping (agente enviou)
    global ANTECEDENCIA_REINICIO_MIN
    ANTECEDENCIA_REINICIO_MIN = cfg.intervalo_metricas_min + 5   # v3.16: o PC busca a cada intervalo
    url = f"http://localhost:{cfg.web_porta}"

    if args.info:  # usado pelo instalar_servidor.ps1
        print(json.dumps(dict(porta=cfg.web_porta, endereco=cfg.web_endereco, porta_agente=cfg.porta_agente,
                              link=f"http://{socket.gethostname()}:{cfg.web_porta}",
                              senha=bool(cfg.web_usuario or cfg.web_senha))))
        return

    # sem SO_REUSEADDR: no Windows ele deixaria um segundo monitor abrir a mesma porta
    ThreadingHTTPServer.allow_reuse_address = False
    try:
        servidor = ThreadingHTTPServer((cfg.web_endereco, cfg.web_porta), None)
    except OSError:
        log.info("Ja existe um monitor rodando na porta %s; abrindo o painel.", cfg.web_porta)
        if not args.sem_navegador:
            webbrowser.open(url)
        return

    db = Banco(pasta / "monitor.db")
    monitor = Monitor(cfg, db)
    app = App(cfg, db, monitor)
    app.servidor = servidor
    servidor.RequestHandlerClass = criar_handler(app)
    log.info("Monitor de Filiais v%s iniciado. Painel: http://%s:%s (pasta %s)", VERSAO, socket.gethostname(),
             cfg.web_porta, pasta)
    if cfg.web_endereco != "127.0.0.1" and not (cfg.web_usuario or cfg.web_senha):
        log.warning("Painel aberto para a rede SEM senha ([web] usuario/senha no config.ini)")
    srv_agentes = iniciar_servidor_agentes(app, pasta)
    monitor.start()
    if not args.sem_navegador:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    monitor.parar.set()
    monitor.acordar.set()
    if srv_agentes:
        srv_agentes.shutdown()
    log.info("Monitor encerrado.")


if __name__ == "__main__":
    main()
