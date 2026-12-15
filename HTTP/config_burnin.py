#!/usr/bin/python3
# config_burnin: configura o DM4820 32CX ou 48VS (xNOS) para o teste de burn-in, gera
# trafego (storm) em todas as portas e verifica contadores, integridade do trafego e saude
# do equipamento. Evolucao do config_burnin_V3.py.
#
# Placas (--board, default 32cx; depois do config os outros modos usam a do estado):
#   32cx: C1..C32 (100G) + X1, X2 (10G)   -> 17 pares, VLAN 100..116 (X1<->X2 = 116)
#   48vs: Y1..Y48 (25G)  + C1..C8 (100G)  -> 28 pares, VLAN 100..127
#         (Y1<->Y2 = 100 ... Y47<->Y48 = 123, C1<->C2 = 124 ... C7<->C8 = 127)
#
# Topologia de trafego (igual ao V3):
#   - Cada PAR de portas consecutivas (na ordem de indice fisico) e isolado em sua
#     propria VLAN, comecando na VLAN 100 (par 0 -> 100, par 1 -> 101, ...).
#   - MAC learning desabilitado na VLAN e por porta: o broadcast e inundado para o
#     unico outro membro da VLAN (a porta-par).
#   - Com loopback em todas as portas, o quadro volta pela porta e e inundado de novo
#     para a porta-par -> storm auto-sustentado que satura o par.
#   - ACL L2 de ingress NO_IPV6 descarta o IPv6 gerado pelo proprio SONiC.
#
# Verificacao de perda (novo):
#   O storm nao tem um "In = Out" natural, entao cada ciclo CONGELA o trafego para
#   fazer uma contagem exata:
#   1. Cada par injeta quadros com um SRC MAC proprio (00:00:00:00:00:<par+1>).
#   2. No congelamento, uma regra de ACL por par (DROP por SRC MAC) e criada. Todo
#      quadro vivo do par termina descartado por essa regra, entao o contador da regra
#      e exatamente o numero de quadros que sobreviveram:
#         perdidos no par = injetados - contador da regra
#      Isso mede a perda fim a fim (enlace + modulo + ASIC), sem depender da
#      semantica dos contadores de porta.
#   3. Com o trafego parado, os contadores de porta ficam estaticos e o balanco por
#      porta e exato: como cada porta esta em loopback, todo quadro transmitido volta
#      pela propria porta:  TX_OK - RX_OK - RX_ERR == 0  (perda no enlace da porta).
#   4. A regra e removida e o storm e semeado de novo.
#
# Uso:
#   config_burnin.py config   [start_port end_port] [--board 32cx|48vs]
#                                                    # configura, grava baseline e inicia o storm
#   config_burnin.py traffic                         # apenas injeta trafego (soma ao storm atual)
#   config_burnin.py verify                          # checagem sem parar o trafego
#   config_burnin.py cycle                           # congela, contagem exata, ressemeia
#   config_burnin.py stop                            # congela, contagem exata final, NAO ressemeia
#   config_burnin.py health                          # saude: reboot, links, temp, fan, PSU, core, syslog
#   config_burnin.py precheck [--ref-time T]         # antes do teste: relogio, temp, fan, PSU, system-health
#   config_burnin.py prelog   [--clear]              # antes do teste: primeiro boot pos-FT + resumo do log
#                                                    # anterior; --clear limpa o syslog para o teste
#   config_burnin.py collect  [--techsupport]        # empacota estado, health, info e syslog em .tar.gz
#   config_burnin.py selftest                        # confere se o equipamento tem o necessario (somente leitura)
#
# Opcoes:
#   --board B       placa: 32cx (default) ou 48vs. No config define as portas do teste (falta
#                   de porta esperada no ConfigDB e erro); nos demais modos tem de bater com
#                   a placa gravada no estado pelo config
#   --count N      quadros injetados por porta (default 200)
#   --wait S        espera apos a injecao antes de medir a utilizacao (default 5)
#   --drain S       espera apos o congelamento antes da contagem exata (default 15;
#                   deve ser maior que o intervalo de polling de contadores de ACL)
#   --monitor       (config/verify) verifica periodicamente sem parar o trafego
#   --interval S    intervalo do modo monitor (default 60)
#   --techsupport   (collect) inclui o dump do 'show techsupport'
#   --fec_none      (config) portas sem FEC (default): todo bit errado vira erro de CRC
#   --fec_rs        (config) RS-FEC nas portas de 25G ou mais (X1/X2 de 10G seguem sem
#                   FEC); o erro corrigido e contado no CPSS e o nao corrigivel reprova
#   --fec_error T   (config/verify, com --fec_rs) BER pre-FEC maximo aceito (ex.: 1e-12);
#                   default 0 = nenhum erro corrigido aceito. No verify, sobrepoe o do config
#   --fec_off_ports L (config, com --fec_rs) portas que ficam sem FEC, separadas por virgula
#                   (ex.: C2,C17 ou Ethernet4); nelas vale o criterio de CRC do --fec_none
#
# Toda execucao termina com uma linha "BURNIN_JSON {...}" para a jiga (DM8630)
# interpretar. Codigo de saida: 0 = PASSOU, 1 = FALHOU, 2 = erro de execucao.

import sys
import os
import re
import json
import glob
import gzip
import shlex
import shutil
import socket
import tarfile
import argparse
import time
import datetime
import calendar
import subprocess
import warnings

# VLAN base do primeiro par (par C1/C2 -> VLAN 100).
BASE_VLAN = 100

# Criterios de aprovacao.
MIN_UTIL = 95.0     # RX_UTIL e TX_UTIL devem ficar acima de 95% com o storm ativo.
WIRE_TOL = 0        # diferenca maxima aceita no balanco TX - RX por porta (trafego parado).
QUIET_MAX_PKTS = 20 # pacotes maximos por porta em ~2.5 s para considerar o trafego parado.

# Cores ANSI para o parecer final.
GREEN = "\033[92m"
RED = "\033[91m"
BOLD = "\033[1m"
RESET = "\033[0m"

# ACL para bloquear IPv6 em L2 (ethernet-type 86DD). As regras de congelamento do
# storm tambem sao criadas nessa tabela.
ACL_TABLE_NAME = "NO_IPV6"
ACL_RULE_NAME = "RULE_100"
ETHERTYPE_IPV6 = 0x86DD  # 34525
ETHERTYPE_IPV4 = 0x0800  # 2048, tipo dos quadros do storm
DRAIN_RULE = "FREEZE_DRAIN"
DRAIN_TIMEOUT = 30  # segundos para o storm de uma rodada anterior parar
FREEZE_PREFIX = "FREEZE_"
FREEZE_PRIORITY = "9800"

# Arquivos de trabalho ficam ao lado do script (diretorio persistente no equipamento;
# a perda do estado depois de um reboot tambem e detectada pelo boot_id).
WORK_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(WORK_DIR, "burnin_state.json")
# Registro de cada rodada do --monitor (o console se perde); vai no collect.
MONITOR_LOG = os.path.join(WORK_DIR, "burnin_monitor.log")
JSON_TAG = "BURNIN_JSON"

# Syslog: niveis que reprovam e excecoes (regex) a levantar nas primeiras execucoes
# em um equipamento bom.
LOG_FAIL_LEVELS = ("EMERG", "ALERT", "CRIT", "ERR")
LOG_IGNORE = [
    # Bug do xNOS V1.4.9.1: o subagente SNMP quebra ao ler a mudanca de estado das
    # interfaces (JSONDecodeError em rfc2863.py); dispara com a troca de FEC do config.
    r"snmp#snmp-subagent.*MIBUpdater\.start\(\) caught an unexpected exception",
    # Reacao a remocao das interfaces L3 no config (rotas fe80::/64 sem next-hop).
    r"bgp#fpmsyncd.*NextHop group id \d+ not found\. Dropping the route fe80::/64",
    # Bug do xNOS: o stormond grava as estatisticas do eMMC a cada 24 h de pmon no ar num
    # diretorio que nao existe na imagem (/usr/share/stormond); nao indica falha do disco.
    r"pmon#StorageCommon: Unable to sync state_db to disk: .*fsio-rw-stats\.json",
]
LOG_FILES = "/var/log/syslog*"

# Modo prelog: primeiro boot pos-FT e resumo do log anterior ao teste (vai no collect).
PRELOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prelog")
PRELOG_BOOT_MAX = 900   # janela maxima do boot (s) se o fim nao for identificado
BOOT_MERGE = 120        # kernels a menos disso (s) do anterior sao o mesmo boot

# Comandos de coleta de informacao do equipamento (saida vai para o collect).
INFO_COMMANDS = [
    "show version",
    "show platform summary",
    "show platform syseeprom",
    "show platform temperature",
    "show platform fan",
    "show platform psustatus",
    "show system-health summary",
    "show interfaces status",
    "show interfaces transceiver presence",
    "show reboot-cause",
    "show reboot-cause history",
    "uptime",
    "docker ps",
    "ls -l /var/core",
    "portstat",
    "aclshow -a",
]

# Contadores SAI lidos do COUNTERS_DB (mesmas definicoes usadas pelo portstat).
SAI = "SAI_PORT_STAT_"
COUNTER_FIELDS = {
    "RX_OK": ("IF_IN_UCAST_PKTS", "IF_IN_NON_UCAST_PKTS"),
    "RX_ERR": ("IF_IN_ERRORS",),
    "RX_FCS": ("ETHER_STATS_CRC_ALIGN_ERRORS",),
    "RX_DRP": ("IF_IN_DISCARDS",),
    "RX_OVR": ("ETHER_RX_OVERSIZE_PKTS",),
    "TX_OK": ("IF_OUT_UCAST_PKTS", "IF_OUT_NON_UCAST_PKTS"),
    "TX_ERR": ("IF_OUT_ERRORS",),
    "TX_DRP": ("IF_OUT_DISCARDS",),
    "TX_OVR": ("ETHER_TX_OVERSIZE_PKTS",),
}

# Contadores que devem ficar zerados durante todo o teste.
ZERO_COUNTERS = ("RX_ERR", "RX_FCS", "RX_OVR", "TX_ERR", "TX_DRP", "TX_OVR")

# Espera apos o config antes de abrir a janela do syslog. Os ERR transitorios da
# reconfiguracao (fpmsyncd, snmp) ja estao no LOG_IGNORE; sobra uma margem curta.
LOG_SETTLE = 10

# Diferenca maxima entre o relogio do equipamento e o da jiga (s). O equipamento fica
# sem NTP no teste: a tolerancia pega RTC errado (ex.: 2008) e nao a deriva normal.
CLOCK_TOL = 3600

# Espera maxima pelo link das portas depois da troca de FEC no config (s).
LINK_TIMEOUT = 180

# FEC conferido no ASIC pelo CLI do CPSS (o teste depende do FEC desligado: com RS-FEC o
# erro de bit e corrigido e nao chega ao CRC). O numero da porta no CPSS e a primeira lane
# da porta no ConfigDB, nao o N do EthernetN (Ethernet60 = 64, Ethernet124 = 60).
CPSS_FEC_CMD = "docker exec syncd mrvlcmd -c 'cpss-api call cpssDxChPortFecModeGet devNum 0 portNum {}'"
CPSS_FEC_OFF = "CPSS_DXCH_PORT_FEC_MODE_DISABLED_E"

# RS-FEC (--fec_rs): so nas portas de 25G ou mais; as de 10G (X1, X2) ficam sem FEC.
# O SAI do xNOS nao publica contador de FEC no COUNTERS_DB (nem 'show interfaces counters
# fec-stats'): os contadores vem do CPSS, o mesmo comando do FT (marvell_utils GET_FEC).
# Sem link o CPSS responde GT_BAD_PARAM.
# O mrvlcmd do xNOS gera core dump (general protection fault na saida, /var/core) sempre
# que recebe 3 ou mais comandos num mesmo -c; com 1 ou 2 nao. Por isso no maximo 2
# comandos por mrvlcmd, todos num docker exec so (a partida do mrvlcmd custa ~0,9 s).
MRVLCMD_MAX_CALLS = 2
FEC_RS_MIN_SPEED = 25000
CPSS_RSFEC_CALL = "cpss-api call cpssDxChRsFecCounterGet devNum 0 portNum {}"
FEC_FIELDS = ("corrected", "uncorrected", "symbols")
# Acumulado do FEC fora do burnin_state.json: e gravado logo apos cada leitura do CPSS
# (inclusive pelo verify), para nao perder contagem se o contador zerar na leitura.
FEC_STATE_FILE = os.path.join(WORK_DIR, "burnin_fec.json")

# Resultado da adaptacao do receptor (CTLE/DFE) de cada lane, lido no collect. Vale ate o
# link subir de novo, entao e o estado da mesma sessao em que os contadores foram medidos.
CPSS_SERDES_CMD = ("docker exec syncd mrvlcmd -c 'cpss-api call cpssDxChPortSerdesAutoTuneResultsGet "
                   "devNum 0 portNum {} laneNum {}'")
# Limites dos taps do DFE acima dos quais o receptor esta ruim (Marvell TB-356, Falcon
# SERDES Tuning): (primeiro tap, ultimo tap, |valor| maximo). DFE[0] e DFE[1] sao ganhos.
DFE_LIMITS = ((2, 3, 25), (4, 7, 12), (8, 12, 7))

# Nome de painel por porta (alias do ConfigDB: C1..C32, X1, X2 no 32CX; Y1..Y48, C1..C8 no 48VS).
PORT_ALIAS = {}

# Perfis de placa: portas de painel esperadas (as do teste), na ordem do painel.
BOARDS = {
    "32cx": {"title": "DM4820 32CX",
             "ports": ["C{}".format(i) for i in range(1, 33)] + ["X1", "X2"]},
    "48vs": {"title": "DM4820 48VS",
             "ports": ["Y{}".format(i) for i in range(1, 49)] + ["C{}".format(i) for i in range(1, 9)]},
}
DEFAULT_BOARD = "32cx"
# Placa ativa: definida em main() pelo --board (config) ou pelo estado (demais modos).
BOARD = DEFAULT_BOARD


# ----------------------------------------------------------------------------------
# Utilitarios
# ----------------------------------------------------------------------------------

def _s(value):
    # swsssdk pode devolver bytes dependendo da versao.
    if isinstance(value, bytes):
        return value.decode(errors="ignore")
    return value


def run(command):
    # Imprime e executa o comando de configuracao (mesma mecanica do snake_test).
    print(command)
    os.system(command)


def run_cmd(command, timeout=120):
    # Executa um comando e devolve (codigo, saida). Nunca levanta excecao.
    try:
        result = subprocess.run(command, shell=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, universal_newlines=True,
                                timeout=timeout)
        return result.returncode, result.stdout
    except subprocess.TimeoutExpired:
        return -1, "TIMEOUT ({} s)".format(timeout)
    except Exception as exc:
        return -1, "ERRO: {}".format(exc)


def read_file(path, default=""):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except Exception:
        return default


def boot_id():
    # Muda a cada boot: detecta reboot entre as chamadas da jiga.
    return read_file("/proc/sys/kernel/random/boot_id")


def format_elapsed(seconds):
    # Formata a duracao em HH:MM:SS.
    seconds = int(seconds)
    return "{:02d}:{:02d}:{:02d}".format(seconds // 3600, (seconds % 3600) // 60, seconds % 60)


def load_state():
    try:
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return None


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.rename(tmp, STATE_FILE)


def emit_json(result):
    # Linha unica para a jiga interpretar via pexpect.
    print("{} {}".format(JSON_TAG, json.dumps(result, sort_keys=True)))


def config_db_connect():
    # Imagens SONiC mais novas (Debian 12) trazem so o swsscommon; as antigas, o swsssdk.
    try:
        from swsscommon.swsscommon import ConfigDBConnector
    except ImportError:
        from swsssdk import ConfigDBConnector
    config_db = ConfigDBConnector()
    config_db.connect()
    return config_db


def db_connect(name):
    # Conecta em um banco do redis (COUNTERS_DB, APPL_DB, STATE_DB).
    try:
        from swsscommon.swsscommon import SonicV2Connector
        db = SonicV2Connector()
    except ImportError:
        from swsssdk import SonicV2Connector
        db = SonicV2Connector(host="127.0.0.1")
    db_id = getattr(db, name)
    db.connect(db_id)
    return db, db_id


def get_asic_type():
    # Broadcom usa indices base-1 no ConfigDB; os demais ASICs usam base-0.
    from sonic_py_common import device_info
    version_info = device_info.get_sonic_version_info()
    if version_info:
        return version_info.get('asic_type')
    return None


def import_scapy():
    # Silencia os CryptographyDeprecationWarning (Blowfish/CAST5) emitidos quando o
    # Scapy importa a camada IPsec. Precisa vir ANTES do import.
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    try:
        from cryptography.utils import CryptographyDeprecationWarning
        warnings.filterwarnings("ignore", category=CryptographyDeprecationWarning)
    except Exception:
        pass
    import scapy.all as scapy_all
    return scapy_all


# ----------------------------------------------------------------------------------
# Portas e pares
# ----------------------------------------------------------------------------------

def get_ordered_ports(config_db, start_port=None, end_port=None):
    # Le a tabela PORT do ConfigDB e devolve as portas ordenadas pelo indice fisico.
    # Sem intervalo explicito retorna TODAS as portas (inclui Ethernet128/129).
    port_dict = config_db.get_table('PORT')
    port_list = sorted(port_dict.items(), key=lambda x: int(x[1]['index']))
    for name, attrs in port_list:
        if attrs.get('alias'):
            PORT_ALIAS[name] = attrs['alias']

    if start_port is None or end_port is None:
        return [name for name, _attrs in port_list]

    asic_type = get_asic_type()
    ports = []
    for name, attrs in port_list:
        if asic_type == "broadcom":
            index = int(attrs['index']) - 1
        else:
            index = int(attrs['index'])
        if index < (start_port - 1) or index > (end_port - 1):
            continue
        ports.append(name)
    return ports


def board_ports(config_db, board, start_port=None, end_port=None):
    # Portas do teste da placa: as da tabela PORT (ordem do indice fisico, intervalo
    # opcional) cujo nome de painel esta no perfil. Sem intervalo, toda porta do perfil
    # tem de existir: com a placa errada (--board) o config falha logo.
    ports = get_ordered_ports(config_db, start_port, end_port)
    expected = BOARDS[board]["ports"]
    selected = [p for p in ports if panel_name(p) in expected]
    if start_port is None or end_port is None:
        found = set(panel_name(p) for p in selected)
        missing = [name for name in expected if name not in found]
        if missing:
            raise RuntimeError("Portas do {} ausentes no ConfigDB: {} (placa certa no --board?)".format(
                BOARDS[board]["title"], ", ".join(missing)))
    return selected


def build_pairs(ports):
    # Pares consecutivos: VLAN e SRC MAC proprios por par.
    pairs = []
    for pair_index in range(len(ports) // 2):
        pairs.append({
            "vid": BASE_VLAN + pair_index,
            "ports": [ports[2 * pair_index], ports[2 * pair_index + 1]],
            "mac": "00:00:00:00:00:{:02x}".format(pair_index + 1),
        })
    return pairs


def fallback_panel_name(board, n):
    # Nome de painel a partir do N do EthernetN, para porta sem alias no ConfigDB:
    #   32cx: N de 0 a 124 (passo 4) -> C(N/4 + 1); N >= 128 -> X(N - 127)
    #   48vs: N de 0 a 47            -> Y(N + 1);   N >= 48 (passo 4) -> C((N - 48)/4 + 1)
    if board == "48vs":
        if n < 48:
            return "Y{}".format(n + 1)
        return "C{}".format((n - 48) // 4 + 1)
    if n >= 128:
        return "X{}".format(n - 127)
    return "C{}".format(n // 4 + 1)


def panel_name(port):
    # Rotulo da porta de painel: alias do ConfigDB; sem alias, deduzido do nome SONiC.
    if port in PORT_ALIAS:
        return PORT_ALIAS[port]
    try:
        n = int(port.replace("Ethernet", ""))
    except ValueError:
        return port
    return fallback_panel_name(BOARD, n)


def port_label(port):
    return "{} ({})".format(port, panel_name(port))


# ----------------------------------------------------------------------------------
# Configuracao
# ----------------------------------------------------------------------------------

def do_config(config_db, ports, pairs, fec_plan):
    # Cria as VLANs (uma por par), desabilita MAC learning, associa as portas em pares
    # untagged, desabilita MAC learning por porta e grava o FEC de cada porta (fec_plan).
    if len(ports) % 2 != 0:
        print("AVISO: numero de portas impar ({}). A ultima porta ficara sem par.".format(len(ports)))

    print("Mapa de pares (todas as portas com loopback fisico):")
    for pair in pairs:
        print("  VLAN {}: {} <-> {}  (SRC MAC {})".format(
            pair["vid"], port_label(pair["ports"][0]), port_label(pair["ports"][1]), pair["mac"]))

    # Gravado direto no CONFIG_DB, numa conexao so: os mesmos campos que os comandos
    #   config vlan add / config vlan mac_learning / config vlan member add -u /
    #   config interface mac_learning / config interface fec
    # gravam (conferido no CONFIG_DB do xNOS V1.4.9.1), sem as 136 chamadas do 'config'.
    for pair in pairs:
        config_db.set_entry("VLAN", "Vlan{}".format(pair["vid"]),
                            {"vlanid": str(pair["vid"]), "mac_learning": "disable"})
    for pair in pairs:
        for port in pair["ports"]:
            config_db.set_entry("VLAN_MEMBER", ("Vlan{}".format(pair["vid"]), port),
                                {"tagging_mode": "untagged"})
            config_db.mod_entry("PORT", port, {"learn_mode": "disable", "fec": fec_plan[port]})
    print("VLANs, membros, learning e FEC gravados no CONFIG_DB ({} pares; FEC rs em {} portas)".format(
        len(pairs), sum(1 for p in ports if fec_plan[p] == "rs")))


def wait_links(ports, fec_plan, timeout=LINK_TIMEOUT):
    # A troca de FEC reinicia o link das portas: espera o FEC chegar no APPL_DB (aplicado
    # pelo portmgrd) e depois todas as portas up por 3 leituras seguidas, antes do baseline.
    # Logo depois da gravacao a porta ainda pode estar up com o FEC antigo.
    db, appl_db = db_connect("APPL_DB")
    start = time.time()
    while time.time() - start < 30:
        if all(_s(db.get(appl_db, "PORT_TABLE:" + p, "fec")) == fec_plan[p] for p in ports):
            break
        time.sleep(1)
    time.sleep(3)
    down = list(ports)
    stable = 0
    while time.time() - start < timeout:
        down = [p for p in ports if _s(db.get(appl_db, "PORT_TABLE:" + p, "oper_status")) != "up"]
        stable = stable + 1 if not down else 0
        if stable >= 3:
            break
        time.sleep(2)
    print("Links: {} de {} up em {} s".format(len(ports) - len(down), len(ports), int(time.time() - start)))
    return down


def port_lanes(config_db, port):
    # Lanes da porta no ConfigDB; a primeira e o numero da porta no CPSS.
    lanes = (config_db.get_entry("PORT", port) or {}).get("lanes", "")
    return [int(lane) for lane in re.findall(r"\d+", lanes)]


def read_serdes(config_db, ports):
    # {porta: [{"lane", "eo", "dfe", "bad"} ou {"lane", "erro"}]} de todas as lanes.
    result = {}
    for port in ports:
        lanes = port_lanes(config_db, port)
        entries = []
        for lane in range(len(lanes)):
            out = run_cmd(CPSS_SERDES_CMD.format(lanes[0], lane), timeout=30)[1]
            dfe = re.search(r"DFE=\{([^}]*)\}", out)
            eo = re.search(r"EO=(-?\d+)", out)
            if not dfe or not eo:
                entries.append({"lane": lane, "erro": "sem leitura"})
                continue
            taps = [int(v) for v in re.findall(r"-?\d+", re.sub(r"\[\d+\]=", "", dfe.group(1)))]
            bad = ["DFE{}-{}={}".format(first, last, max(taps[first:last + 1], key=abs))
                   for first, last, limit in DFE_LIMITS
                   if len(taps) > last and max(abs(v) for v in taps[first:last + 1]) > limit]
            entries.append({"lane": lane, "eo": int(eo.group(1)), "dfe": taps, "bad": bad})
        result[port] = entries
    return result


def serdes_summary(port, entries, eo_median, modules):
    # Uma linha por porta: EO minimo (e a mediana do equipamento), DFE e modulo.
    eos = [e["eo"] for e in entries if "eo" in e]
    bad = ["L{} {}".format(e["lane"], b) for e in entries for b in e.get("bad", [])]
    text = "EO min {} (mediana do equipamento {}), DFE {}".format(
        min(eos) if eos else "-", eo_median, "FORA DO LIMITE: " + ", ".join(bad) if bad else "dentro do limite")
    if any("erro" in e for e in entries):
        text += ", lanes sem leitura"
    return text + ", modulo {}".format(modules.get(port_label(port), "?"))


def collect_serdes(config_db, ports, state, modules, out_dir):
    # Grava serdes.txt (todas as lanes) e devolve as portas com DFE fora do limite e o
    # parecer de cada porta que teve erro de recepcao (RX_ERR/RX_FCS) desde o baseline.
    serdes = read_serdes(config_db, ports)
    eos = sorted(e["eo"] for entries in serdes.values() for e in entries if "eo" in e)
    eo_median = eos[len(eos) // 2] if eos else "-"
    alert = dict((port_label(p), serdes_summary(p, entries, eo_median, modules))
                 for p, entries in serdes.items() if any(e.get("bad") for e in entries))
    error_ports = {}
    if state.get("baseline"):
        snap = read_counters(ports)
        for port in ports:
            cur, base = snap.get(port), state["baseline"].get(port)
            if cur and base and (cur["RX_FCS"] - base["RX_FCS"] or cur["RX_ERR"] - base["RX_ERR"]):
                error_ports[port_label(port)] = "RX_FCS {} RX_ERR {}: {}".format(
                    cur["RX_FCS"] - base["RX_FCS"], cur["RX_ERR"] - base["RX_ERR"],
                    serdes_summary(port, serdes.get(port, []), eo_median, modules))
    lines = ["Adaptacao do receptor por lane (cpssDxChPortSerdesAutoTuneResultsGet)",
             "DFE = taps 2..12; limites TB-356: |DFE2-3| <= 25, |DFE4-7| <= 12, |DFE8-12| <= 7",
             "EO mediana do equipamento: {}".format(eo_median), ""]
    for port, entries in serdes.items():
        lines.append("{:<20} {}".format(port_label(port), modules.get(port_label(port), "")))
        for e in entries:
            if "erro" in e:
                lines.append("    L{} {}".format(e["lane"], e["erro"]))
            else:
                lines.append("    L{} EO={:<4} DFE={}{}".format(e["lane"], e["eo"], e["dfe"][2:],
                                                           "   <-- " + ", ".join(e["bad"]) if e["bad"] else ""))
    if error_ports:
        lines += ["", "Portas com erro de recepcao:"] + ["    {}: {}".format(k, v) for k, v in error_ports.items()]
    with open(os.path.join(out_dir, "serdes.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    return alert, error_ports


def hw_fec_mismatch(config_db, ports, fec_plan):
    # Le o FEC de cada porta no ASIC. Devolve (portas com FEC diferente do fec_plan,
    # portas sem leitura). none = DISABLED; rs = qualquer modo RS_FEC.
    wrong = []
    unknown = []
    for port in ports:
        lanes = port_lanes(config_db, port)
        out = run_cmd(CPSS_FEC_CMD.format(lanes[0]), timeout=30)[1] if lanes else ""
        mode = re.search(r'mode="(\w+)"', out)
        if not mode:
            unknown.append(port)
        elif (mode.group(1) == CPSS_FEC_OFF) != (fec_plan[port] == "none") or (
                fec_plan[port] == "rs" and "RS_FEC" not in mode.group(1)):
            wrong.append(port)
    if unknown:
        print("AVISO: FEC no ASIC sem leitura em {}".format(", ".join(panel_name(p) for p in unknown)))
    print("FEC no ASIC: {} de {} portas como a config".format(len(ports) - len(wrong) - len(unknown), len(ports)))
    return wrong, unknown


def port_speeds(config_db, ports):
    # Velocidade de cada porta no ConfigDB (Mb/s).
    return dict((p, int((config_db.get_entry("PORT", p) or {}).get("speed") or 0)) for p in ports)


def build_fec_plan(speeds, fec, off_ports=()):
    # FEC de cada porta: o pedido nas de 25G ou mais, none nas de 10G e nas de off_ports.
    return dict((p, fec if speed >= FEC_RS_MIN_SPEED and p not in off_ports else "none")
                for p, speed in speeds.items())


def resolve_ports(names, ports):
    # Nomes do painel (C2, X1) ou do SONiC (Ethernet4) -> portas do teste; erro se algum nao existir.
    by_name = {}
    for port in ports:
        by_name[port.lower()] = port
        by_name[panel_name(port).lower()] = port
    unknown = [n for n in names if n.lower() not in by_name]
    if unknown:
        raise RuntimeError("Portas desconhecidas em --fec_off_ports: {}".format(", ".join(unknown)))
    return [by_name[n.lower()] for n in names]


def parse_rsfec(block):
    # Uma resposta do cpssDxChRsFecCounterGet; None se nao for GT_OK.
    #   rsfecCounters={ correctFecCodeword=0x0, symbolError={ [0]=0, 0, 0, 0 },
    #                   correctedFecCodeword=0x0, uncorrectedFecCodeword=0x0, total_cw_received=0x0 }
    if "result=GT_OK" not in block:
        return None

    def num(name):
        found = re.search(r"\b" + name + r"=(0x[0-9a-fA-F]+|\d+)", block)
        return int(found.group(1), 0) if found else None
    result = {"corrected": num("correctedFecCodeword"), "uncorrected": num("uncorrectedFecCodeword"),
              "total": num("total_cw_received"), "symbols": None}
    if result["corrected"] is None or result["uncorrected"] is None:
        return None
    symbols = re.search(r"symbolError=\{([^}]*)\}", block)
    if symbols:
        values = re.findall(r"0x[0-9a-fA-F]+|\d+", re.sub(r"\[\d+\]=", "", symbols.group(1)))
        result["symbols"] = sum(int(v, 0) for v in values)
    return result


def read_rsfec(config_db, ports, repeat=1):
    # Contadores de RS-FEC de todas as portas, repeat leituras seguidas de cada uma, em
    # grupos de MRVLCMD_MAX_CALLS comandos por mrvlcmd. Devolve {porta: [leitura ou None, ...]}.
    by_lane = {}
    calls = []
    for port in ports:
        lanes = port_lanes(config_db, port)
        if lanes:
            by_lane[lanes[0]] = port
            calls += [CPSS_RSFEC_CALL.format(lanes[0])] * repeat
    result = dict((p, []) for p in ports)
    if not calls:
        return result
    script = "; ".join("mrvlcmd -c {}".format(shlex.quote("\n".join(calls[i:i + MRVLCMD_MAX_CALLS])))
                       for i in range(0, len(calls), MRVLCMD_MAX_CALLS))
    out = run_cmd("docker exec syncd sh -c {}".format(shlex.quote(script)), timeout=180)[1]
    for block in out.split("cpss-api call cpssDxChRsFecCounterGet")[1:]:
        lane = re.match(r"\s*devNum 0 portNum (\d+)", block)
        if lane and int(lane.group(1)) in by_lane:
            result[by_lane[int(lane.group(1))]].append(parse_rsfec(block))
    return result


def fec_load():
    try:
        with open(FEC_STATE_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return None


def fec_save(fec_data):
    tmp = FEC_STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(fec_data, f, indent=1, sort_keys=True)
    os.rename(tmp, FEC_STATE_FILE)


def fec_start(config_db, ports):
    # Ponto zero do FEC, logo antes do baseline. Duas leituras seguidas de cada porta
    # mostram se o CPSS zera o contador na leitura: zerando, a segunda cobre so os ms
    # entre as duas e o total de palavras recebidas cai; acumulando, nunca cai. So vale
    # porta com total: no 32CX (xNOS V1.4.9.1) o CPSS devolve total_cw_received sempre 0.
    # Sem como decidir, assume que zera (como medido no 48VS em 28/11/2026): somar
    # leituras acumuladas so exagera o erro, o contrario esconderia. Devolve as portas
    # sem leitura.
    raw = read_rsfec(config_db, ports, repeat=2)
    votes = [r[1]["total"] < r[0]["total"] for r in raw.values()
             if len(r) == 2 and r[0] and r[1] and r[0]["total"] and r[1]["total"] is not None]
    clear_on_read = not votes or 2 * sum(votes) >= len(votes)
    print("Contador de RS-FEC do CPSS {} na leitura ({})".format(
        "zera" if clear_on_read else "acumula, nao zera",
        "{} portas avaliadas".format(len(votes)) if votes else "sem total de palavras no CPSS, assumido"))
    fec_data = {"clear_on_read": clear_on_read, "start_time": time.time(), "read_time": time.time(),
                "ports": {}}
    for port in ports:
        last = (raw.get(port) or [None])[-1]
        fec_data["ports"][port] = {"last": last, "acc": dict((k, 0) for k in FEC_FIELDS), "unread": 0}
    fec_save(fec_data)
    return [p for p in ports if not fec_data["ports"][p]["last"]]


def fec_update(config_db):
    # Le o CPSS e soma ao acumulado, gravando em seguida: com contador que zera na
    # leitura, toda leitura (verify, cycle, collect, monitor) tem de entrar no arquivo.
    # Leitura menor que a anterior num contador que acumula = porta recriada (queda de
    # link): conta a leitura inteira.
    fec_data = fec_load()
    if not fec_data:
        return None
    raw = read_rsfec(config_db, list(fec_data["ports"]))
    for port, entry in fec_data["ports"].items():
        cur = (raw.get(port) or [None])[0]
        if not cur:
            entry["unread"] += 1
            continue
        last = entry["last"]
        for key in FEC_FIELDS:
            if cur[key] is None:
                continue
            if fec_data["clear_on_read"] or not last or last[key] is None or cur[key] < last[key]:
                entry["acc"][key] += cur[key]
            else:
                entry["acc"][key] += cur[key] - last[key]
        entry["last"] = cur
    fec_data["read_time"] = time.time()
    fec_save(fec_data)
    return fec_data


def check_fec(state, fec_data, limit=None):
    # Nao corrigivel reprova sempre; corrigido reprova com BER pre-FEC acima do limite
    # (fec_error do config ou do verify; 0 = nenhum erro corrigido aceito).
    # BER estimado = simbolos com erro / bits recebidos no tempo de teste (velocidade x
    # tempo); cada simbolo errado tem ao menos 1 bit errado, entao e um piso do BER.
    # Sem a contagem de simbolos, usa as palavras corrigidas.
    if not fec_data:
        return {}, ["Contadores de FEC sem estado ({}); rode o config com --fec_rs".format(FEC_STATE_FILE)]
    if limit is None:
        limit = state.get("fec_error") or 0.0
    elapsed = max(fec_data["read_time"] - fec_data["start_time"], 1.0)
    report = {}
    fails = []
    # Ordem do painel (o JSON guarda as portas em ordem alfabetica: Ethernet0, Ethernet100...).
    for port, entry in sorted(fec_data["ports"].items(), key=lambda kv: int(re.sub(r"\D", "", kv[0]) or 0)):
        acc = entry["acc"]
        if not entry["last"]:
            fails.append("{} -> contador de FEC sem leitura no CPSS".format(port_label(port)))
            continue
        # Simbolos com erro >= palavras corrigidas; no 32CX o contador de simbolos fica em 0
        # mesmo com palavras corrigidas, entao vale o maior dos dois.
        errors = max(acc["symbols"] or 0, acc["corrected"])
        bits = state.get("speed", {}).get(port, 0) * 1e6 * elapsed
        ber = errors / bits if bits else 0.0
        report[panel_name(port)] = dict(acc, ber=ber, unread=entry["unread"])
        reasons = []
        if acc["uncorrected"]:
            reasons.append("FEC nao corrigivel {}".format(acc["uncorrected"]))
        if errors and (not limit or ber > limit):
            reasons.append("FEC corrigido {} palavras, {} simbolos, BER {:.1e} (max {:g})".format(
                acc["corrected"], acc["symbols"], ber, limit))
        if reasons:
            fails.append("{} -> {}".format(port_label(port), ", ".join(reasons)))
    return report, fails


def fec_lines(report):
    # Linhas do FEC por porta (monitor e collect).
    return ["{:<6} corrigidas={} nao_corrigiveis={} simbolos={} BER={:.1e} sem_leitura={}".format(
        name, r["corrected"], r["uncorrected"], r["symbols"], r["ber"], r["unread"])
        for name, r in report.items()]


def fec_summary(report):
    # Linha unica de resumo do FEC para a tela (verify/cycle).
    if not report:
        return "FEC: sem leitura"
    worst = max(report, key=lambda n: report[n]["ber"])
    ber = report[worst]["ber"]
    return "FEC: {} portas, corrigidas {}, nao corrigiveis {}, pior BER {:.1e}{}".format(
        len(report), sum(r["corrected"] for r in report.values()),
        sum(r["uncorrected"] for r in report.values()), ber, " ({})".format(worst) if ber else "")


def create_no_ipv6_acl(config_db, all_ports):
    # ACL L2 de ingress que descarta todo IPv6 (ethernet-type 86DD) em todas as portas.
    # Necessaria porque o SONiC gera pacotes IPv6 (ND/RA/MLD) que entrariam no storm com
    # tamanho nao controlado e gerariam logs de SRC MAC igual ao MAC do equipamento.
    #   access-list NO_IPV6 l2 ingress
    #    rule 100 packet-action drop ethernet-type 86DD
    #    bind interface all
    print("Criando ACL {} (drop ethernet-type 86DD) em todas as portas".format(ACL_TABLE_NAME))
    config_db.set_entry("ACL_TABLE", ACL_TABLE_NAME, {
        "policy_desc": ACL_TABLE_NAME,
        "type": "L2",
        "stage": "ingress",
        "ports": all_ports,
    })
    config_db.set_entry("ACL_RULE", (ACL_TABLE_NAME, ACL_RULE_NAME), {
        "PRIORITY": "9900",
        "ETHER_TYPE": str(ETHERTYPE_IPV6),
        "PACKET_ACTION": "DROP",
    })


# ----------------------------------------------------------------------------------
# Trafego
# ----------------------------------------------------------------------------------

def build_packet(scapy_all, src_mac):
    # Quadro Ethernet broadcast de 270 bytes (sem FCS); o SRC MAC identifica o par.
    frame_size = 270
    header_len = 14 + 20 + 8
    payload = 'a' * (frame_size - header_len)
    l2 = scapy_all.Ether(src=src_mac, dst="ff:ff:ff:ff:ff:ff", type=0x0800)
    l3 = scapy_all.IP(src='192.168.10.104', dst='192.168.10.1')
    return l2 / l3 / scapy_all.ICMP() / scapy_all.Raw(payload)


def generate_traffic(pairs, count, wait):
    # Injeta 'count' quadros em CADA porta para semear o storm. Devolve quantos quadros
    # foram injetados por par (base da contagem de perda) e as portas que falharam.
    scapy_all = import_scapy()
    os.system("portstat -c > /dev/null 2>&1")
    injected = {}
    failed = []
    for pair in pairs:
        packet = build_packet(scapy_all, pair["mac"])
        total = 0
        for port in pair["ports"]:
            try:
                scapy_all.sendp(packet, inter=0, count=count, iface=str(port), verbose=False)
                total += count
            except Exception as exc:
                failed.append(port)
                print("FALHA ao injetar em {}: {}".format(port_label(port), exc))
        injected[str(pair["vid"])] = total

    if failed:
        print("Portas onde a injecao de trafego FALHOU: {}".format(
            ", ".join(port_label(p) for p in failed)))

    print("Aguardando {} segundos...".format(wait))
    time.sleep(wait)
    return injected, failed


def freeze_rule(pair, tag):
    return "{}{}_{}".format(FREEZE_PREFIX, pair["vid"], tag)


def freeze(config_db, pairs, tag):
    # Para o storm: cada par ganha uma regra DROP pelo seu SRC MAC. Nomes novos a cada
    # ciclo para o contador comecar do zero (evita snapshot antigo do aclshow -c).
    for pair in pairs:
        config_db.set_entry("ACL_RULE", (ACL_TABLE_NAME, freeze_rule(pair, tag)), {
            "PRIORITY": FREEZE_PRIORITY,
            "SRC_MAC": pair["mac"],
            "PACKET_ACTION": "DROP",
        })


def cleanup_freeze(config_db):
    # Remove todas as regras de congelamento (inclusive sobras de execucao interrompida).
    removed = 0
    for key in list(config_db.get_table("ACL_RULE").keys()):
        if isinstance(key, tuple):
            table, rule = key[0], key[1]
        else:
            table, _sep, rule = str(key).partition("|")
        if table == ACL_TABLE_NAME and rule.startswith(FREEZE_PREFIX):
            config_db.set_entry("ACL_RULE", (table, rule), None)
            removed += 1
    return removed


def moving_ports(ports):
    # Portas que transmitiram mais de QUIET_MAX_PKTS quadros em ~2.5 s.
    snap_a = read_counters(ports)
    time.sleep(2.5)
    snap = read_counters(ports)
    return [p for p in ports if snap_a.get(p) and snap.get(p) and
            snap[p]["TX_OK"] - snap_a[p]["TX_OK"] > QUIET_MAX_PKTS]


def drain_leftover_storm(config_db, ports):
    # Rodada anterior interrompida sem stop e sem reboot deixa o storm em laco: a nova
    # injecao somaria a ele (pares com o dobro de quadros, balanco TX-RX errado). Uma
    # regra DROP por tipo IPv4 (o storm e IPv4 broadcast; o teste e so L2) esvazia todos
    # os lacos, qualquer que seja o SRC MAC; o nome FREEZE_ faz o cleanup_freeze remove-la.
    # Devolve (portas com storm encontrado, portas onde nao parou).
    found = moving_ports(ports)
    if not found:
        return [], []
    print("AVISO: storm de uma rodada anterior ainda ativo em {} portas ({}). Drenando...".format(
        len(found), ", ".join(panel_name(p) for p in found)))
    config_db.set_entry("ACL_RULE", (ACL_TABLE_NAME, DRAIN_RULE), {
        "PRIORITY": FREEZE_PRIORITY,
        "ETHER_TYPE": str(ETHERTYPE_IPV4),
        "PACKET_ACTION": "DROP",
    })
    start = time.time()
    still = found
    while still and time.time() - start < DRAIN_TIMEOUT:
        still = moving_ports(found)
    cleanup_freeze(config_db)
    print("Storm anterior {} em {} s".format("NAO parou" if still else "drenado", int(time.time() - start)))
    return found, still


def read_acl_counts():
    # Le os contadores das regras da tabela via aclshow: {regra: pacotes}.
    _rc, out = run_cmd("aclshow -a -t {}".format(ACL_TABLE_NAME), timeout=60)
    counts = {}
    for line in out.splitlines():
        tokens = line.split()
        if len(tokens) >= 4 and tokens[1] == ACL_TABLE_NAME:
            try:
                counts[tokens[0]] = int(tokens[3].replace(",", ""))
            except ValueError:
                counts[tokens[0]] = None
    return counts


# ----------------------------------------------------------------------------------
# Contadores
# ----------------------------------------------------------------------------------

def read_counters(ports):
    # Contadores exatos por porta direto do COUNTERS_DB.
    db, counters_db = db_connect("COUNTERS_DB")
    name_map = db.get_all(counters_db, "COUNTERS_PORT_NAME_MAP") or {}
    name_map = dict((_s(k), _s(v)) for k, v in name_map.items())
    result = {}
    for port in ports:
        oid = name_map.get(port)
        raw = db.get_all(counters_db, "COUNTERS:" + oid) if oid else None
        if not raw:
            result[port] = None
            continue
        stats = {}
        for key, value in raw.items():
            try:
                stats[_s(key)] = int(_s(value))
            except ValueError:
                pass
        result[port] = dict((name, sum(stats.get(SAI + f, 0) for f in fields))
                            for name, fields in COUNTER_FIELDS.items())
    return result


def stable_baseline(ports, tries=8, gap=1.5):
    # Base das contas exatas. Logo depois que o link sobe o SONiC ainda manda quadros de
    # controle (LLDP...). Se a leitura pega um quadro ja contado no TX e ainda nao no RX
    # da mesma porta, o balanco fica -1 (RX = TX + 1) ate o fim do teste, sem perda no par
    # e sem contador de erro. Le de novo ate duas leituras seguidas, separadas por mais
    # que o intervalo de atualizacao do COUNTERS_DB (~1 s), darem o mesmo TX-RX em todas
    # as portas.
    def diff(snap):
        return dict((p, snap[p]["TX_OK"] - snap[p]["RX_OK"] - snap[p]["RX_ERR"])
                    for p in ports if snap.get(p))
    prev = read_counters(ports)
    for _ in range(tries):
        time.sleep(gap)
        cur = read_counters(ports)
        if diff(cur) == diff(prev) and len(diff(cur)) == len(ports):
            return cur
        prev = cur
    print("AVISO: contadores ainda mudando apos {} leituras; base pode ter +-1".format(tries + 1))
    return cur


def read_portstat():
    return run_cmd("portstat", timeout=60)[1]


def parse_portstat(output):
    # Parseia a saida do portstat em {iface: {campo: valor}}. As colunas RX_BPS/TX_BPS
    # tem espaco no valor (ex.: "4998.14 MB/s"), entao as colunas de UTIL sao achadas
    # pelo sufixo '%'.
    stats = {}
    for line in output.splitlines():
        tokens = line.split()
        if not tokens or not tokens[0].startswith("Ethernet"):
            continue
        pct = [i for i, t in enumerate(tokens) if t.endswith("%")]
        if len(pct) < 2:
            continue
        try:
            stats[tokens[0]] = {
                "RX_UTIL": float(tokens[pct[0]].rstrip("%")),
                "TX_UTIL": float(tokens[pct[1]].rstrip("%")),
            }
        except ValueError:
            continue
    return stats


def check_util(ports, show=True):
    # Storm ativo: RX_UTIL e TX_UTIL acima de MIN_UTIL em todas as portas.
    output = read_portstat()
    if show:
        print(output)
    stats = parse_portstat(output)
    fails = []
    util = {}
    for port in ports:
        s = stats.get(port)
        if s is None:
            fails.append("{} -> sem utilizacao no portstat".format(port_label(port)))
            continue
        util[port] = [s["RX_UTIL"], s["TX_UTIL"]]
        reasons = []
        if s["RX_UTIL"] <= MIN_UTIL:
            reasons.append("RX_UTIL {:.2f}% <= {:.0f}%".format(s["RX_UTIL"], MIN_UTIL))
        if s["TX_UTIL"] <= MIN_UTIL:
            reasons.append("TX_UTIL {:.2f}% <= {:.0f}%".format(s["TX_UTIL"], MIN_UTIL))
        if reasons:
            fails.append("{} -> {}".format(port_label(port), ", ".join(reasons)))
    return util, fails


def check_error_counters(state, snap):
    # Contadores de erro/descarte acumulados desde o baseline (valido com ou sem trafego).
    fails = []
    for port in state["ports"]:
        cur = snap.get(port)
        base = state["baseline"].get(port)
        if not cur or not base:
            fails.append("{} -> sem contador no COUNTERS_DB".format(port_label(port)))
            continue
        reasons = []
        for name in ZERO_COUNTERS:
            delta = cur[name] - base[name]
            if delta != 0:
                reasons.append("{} {}".format(name, delta))
        rx_drp = cur["RX_DRP"] - base["RX_DRP"] - state["excluded_rx_drp"].get(port, 0)
        if rx_drp != 0:
            reasons.append("RX_DRP {}".format(rx_drp))
        if reasons:
            fails.append("{} -> {}".format(port_label(port), ", ".join(reasons)))
    return fails


def check_wire_balance(state, snap):
    # Trafego parado: todo quadro transmitido volta pela propria porta (loopback).
    #   balanco 'a' = TX_OK - RX_OK - RX_ERR   (deve ser 0)
    # O balanco 'b' (subtrai tambem RX_DRP) cobre o ASIC que nao conta em RX_OK o
    # quadro descartado por ACL. A primeira execucao em um equipamento bom mostra qual
    # dos dois fecha em zero; os dois ficam registrados no JSON.
    balance = {}
    fails = []
    for port in state["ports"]:
        cur = snap.get(port)
        base = state["baseline"].get(port)
        if not cur or not base:
            continue
        d = dict((k, cur[k] - base[k]) for k in cur)
        wire_a = d["TX_OK"] - d["RX_OK"] - d["RX_ERR"]
        wire_b = wire_a - d["RX_DRP"]
        balance[port] = {"tx_ok": d["TX_OK"], "rx_ok": d["RX_OK"], "a": wire_a, "b": wire_b}
        if d["RX_OK"] == 0:
            fails.append("{} -> nenhum quadro recebido".format(port_label(port)))
        elif abs(wire_a) > WIRE_TOL and abs(wire_b) > WIRE_TOL:
            fails.append("{} -> balanco TX-RX {} (descontando RX_DRP: {})".format(
                port_label(port), wire_a, wire_b))
    return balance, fails


def check_pair_conservation(state, tag):
    # Quadros vivos no congelamento = contador da regra de cada par.
    counts = read_acl_counts()
    result = {}
    fails = []
    for pair in state["pairs"]:
        vid = str(pair["vid"])
        injected = state["injected"].get(vid, 0)
        alive = counts.get(freeze_rule(pair, tag))
        result[vid] = {"injected": injected, "alive": alive}
        names = "VLAN {} ({} <-> {})".format(vid, panel_name(pair["ports"][0]), panel_name(pair["ports"][1]))
        if alive is None:
            fails.append("{} -> contador da regra de congelamento indisponivel".format(names))
        elif alive != injected:
            fails.append("{} -> {} quadros perdidos (injetados {}, recuperados {})".format(
                names, injected - alive, injected, alive))
    return result, fails


# ----------------------------------------------------------------------------------
# Saude do equipamento
# ----------------------------------------------------------------------------------

def collect_info():
    info = {}
    for command in INFO_COMMANDS:
        info[command] = run_cmd(command, timeout=120)[1]
    return info


def collect_transceivers(ports):
    # Fabricante, modelo e serie do modulo de cada porta (TRANSCEIVER_INFO do STATE_DB).
    # Gravado em toda coleta: sem isso so o sonic_dump das reprovacoes identifica o modulo.
    db, state_db = db_connect("STATE_DB")
    info = {}
    for key in db.keys(state_db, "TRANSCEIVER_INFO|*") or []:
        key = _s(key)
        info[key.split("|", 1)[1]] = db_entry(db, state_db, key)
    known = set(ports)
    extra = sorted((p for p in info if p not in known), key=lambda p: int(re.sub(r"\D", "", p) or 0))
    modules = {}
    for port in list(ports) + extra:
        entry = info.get(port)
        modules[port_label(port)] = ("{} {} SN={}".format(entry.get("manufacturer", "?").strip(),
                                                         entry.get("model", "?").strip(),
                                                         entry.get("serial", "?").strip())
                                     if entry else "sem modulo")
    return modules


def check_reboot(state):
    if state.get("boot_id") != boot_id():
        cause = run_cmd("show reboot-cause", timeout=60)[1].strip()
        return ["REBOOT detectado durante o teste: {}".format(cause)]
    return []


# Dois formatos de linha no syslog do xNOS: o do rsyslog ("Oct  9 14:50:01.68 sonic INFO
# prog: msg") e o ISO do inicio do boot, gravado antes do template do rsyslog e sem nivel
# ("2026-10-07T18:13:53.27+00:00 sonic kernel: msg").
LEGACY_LOG_RE = re.compile(r'^(\w{3})\s+(\d+)\s+(\d\d:\d\d:\d\d)\S*\s+(\S+)\s+([A-Z]+)\s+(.*)$')
ISO_LOG_RE = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S*\s+(\S+)\s+(.*)$')


def syslog_files_chronological():
    # syslog.12.gz (mais antigo) ... syslog.1, syslog (atual)
    def rotation(path):
        m = re.search(r"syslog\.(\d+)", path)
        return int(m.group(1)) if m else 0
    return sorted(glob.glob(LOG_FILES), key=rotation, reverse=True)


def parse_syslog_line(line, now):
    # Devolve (epoch, nivel ou None, mensagem) ou None se a linha nao tiver data.
    m = LEGACY_LOG_RE.match(line)
    if m:
        try:
            ts = datetime.datetime.strptime("{} {} {} {}".format(
                now.year, m.group(1), m.group(2), m.group(3)), "%Y %b %d %H:%M:%S")
        except ValueError:
            return None
        if ts > now + datetime.timedelta(days=1):
            ts = ts.replace(year=now.year - 1)
        return time.mktime(ts.timetuple()), m.group(5), m.group(6).rstrip()
    m = ISO_LOG_RE.match(line)
    if m:
        try:
            ts = datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None
        # Fuso explicito na linha ("+00:00"); o formato do rsyslog usa a hora local
        offset = re.match(r"\S*?([+-])(\d\d):(\d\d)$", line.split()[0])
        delta = 0
        if offset:
            delta = (int(offset.group(2)) * 3600 + int(offset.group(3)) * 60) * (1 if offset.group(1) == "+" else -1)
        return calendar.timegm(ts.timetuple()) - delta, None, m.group(3).rstrip()
    return None


def iter_syslog(now, errors):
    # Linhas de todos os syslog em ordem cronologica: (epoch, nivel, mensagem, linha).
    # No inicio do boot cada linha ISO aparece duas vezes seguidas: a repeticao e descartada.
    last = None
    for path in syslog_files_chronological():
        try:
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", errors="ignore") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if line == last:
                        continue
                    last = line
                    parsed = parse_syslog_line(line, now)
                    if parsed:
                        yield parsed[0], parsed[1], parsed[2], line
        except Exception as exc:
            errors.append("ERRO lendo {}: {}".format(path, exc))


def scan_syslog(start_time):
    # Linhas do syslog desde o inicio do teste com nivel em LOG_FAIL_LEVELS.
    ignore = [re.compile(p) for p in LOG_IGNORE]
    hits = []
    levels = {}
    for ts, level, _msg, line in iter_syslog(datetime.datetime.now(), hits):
        if ts < start_time or level is None:
            continue
        levels[level] = levels.get(level, 0) + 1
        if level in LOG_FAIL_LEVELS and not any(p.search(line) for p in ignore):
            hits.append(line)
    return levels, hits


LINK_DOWN_RE = re.compile(r"updatePortOperStatus: Port (Ethernet\d+) oper state set from up to down")


def link_flaps(start_time, ports, offset=0):
    # Quedas de link das portas do teste desde start_time: {porta: ["HH:MM:SS", ...]}.
    # offset = relogio do equipamento - relogio da jiga: o horario sai no relogio da jiga.
    flaps = {}
    for ts, _level, msg, _line in iter_syslog(datetime.datetime.now(), []):
        if ts < start_time:
            continue
        m = LINK_DOWN_RE.search(msg)
        if m and m.group(1) in ports:
            flaps.setdefault(m.group(1), []).append(time.strftime("%H:%M:%S", time.gmtime(ts - offset)))
    return flaps


def clear_syslog():
    # Apaga os rotacionados, zera o atual e faz o rsyslog reabrir o arquivo.
    for path in glob.glob("/var/log/syslog.*"):
        os.remove(path)
    open("/var/log/syslog", "w").close()
    run_cmd("systemctl kill -s HUP rsyslog", timeout=30)


def normalize_log(msg):
    # Agrupa mensagens que so diferem em numeros (pid, porta, contador, endereco).
    return re.sub(r"\d+", "N", msg)[:220]


def format_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def docker_names():
    _rc, out = run_cmd("docker ps --format '{{.Names}}'", timeout=60)
    return sorted(set(line.strip() for line in out.splitlines() if line.strip()))


def parse_system_health(output):
    # "show system-health summary" -> {"Services": {"status", "reasons"}, "Hardware": {...}}
    sections = {}
    current = None
    in_reasons = False
    for raw in output.splitlines():
        line = raw.strip()
        m = re.match(r"^(\w[\w ]*):$", line)
        if m:
            current = sections.setdefault(m.group(1), {"status": None, "reasons": []})
            in_reasons = False
            continue
        if current is None or not line:
            continue
        if line.startswith("Status:"):
            current["status"] = line.split(":", 1)[1].strip()
            in_reasons = False
        elif line.startswith("Reasons:"):
            current["reasons"].append(line.split(":", 1)[1].strip())
            in_reasons = True
        elif in_reasons:
            current["reasons"].append(line)
    return sections


def check_system_health():
    # Reprova por qualquer motivo de Hardware/Services do system-health, exceto os que o
    # health ja trata com regra propria: PSU ausente (burn-in aceita 1 ou 2 fontes) e fan
    # ausente (ja reportado na checagem de fans).
    _rc, output = run_cmd("show system-health summary", timeout=120)
    sections = parse_system_health(output)
    fails = []
    if not sections:
        return ["system-health sem resposta: {}".format(" ".join(output.split())[:150])], {}
    if "monit.sock connection error" in output or "monit summary" in output:
        fails.append("monit nao responde (supervisor de processos do SONiC parado)")
    for name, info in sections.items():
        if info["status"] == "OK":
            continue
        reasons = [r for r in info["reasons"]
                   if not re.search(r"PSU \d+ is missing or not available|PSU \d+ is out of power|"   # TEMPORARIO
                                    r"fan\S* is missing|monit summary", r)]
        if reasons:
            fails.append("system-health {}: {}".format(name, "; ".join(reasons)))
    return fails, sections


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def db_entry(db, db_id, key):
    return dict((_s(k), _s(v)) for k, v in (db.get_all(db_id, key) or {}).items())


def check_health(state, ref_time=None, precheck=False):
    fails = []
    data = {}

    fails += check_reboot(state)

    # Relogio: comparado com a hora da jiga (acertada pela rede), quando informada
    if ref_time:
        diff = time.time() - ref_time
        data["clock_diff_s"] = int(diff)
        if abs(diff) > CLOCK_TOL:
            fails.append("Relogio do equipamento errado: {} (jiga: {} UTC, diferenca {:+.1f} h)".format(
                time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
                time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ref_time)), diff / 3600.0))

    # Link das portas do teste.
    db, appl_db = db_connect("APPL_DB")
    down = []
    for port in state["ports"]:
        status = _s(db.get(appl_db, "PORT_TABLE:" + port, "oper_status"))
        if status != "up":
            down.append("{}={}".format(panel_name(port), status))
    if down:
        fails.append("Link DOWN: {}".format(", ".join(down)))

    # Core dumps novos.
    cores = []
    for path in glob.glob("/var/core/*"):
        try:
            if os.path.getmtime(path) >= state["start_time"]:
                cores.append(os.path.basename(path))
        except OSError:
            pass
    if cores:
        fails.append("Core dump: {}".format(", ".join(cores)))

    # Containers que estavam no ar no inicio.
    running = docker_names()
    missing = [c for c in state.get("containers", []) if c not in running]
    if missing:
        fails.append("Containers parados: {}".format(", ".join(missing)))

    # Temperatura, fan e PSU pelo STATE_DB (pmon).
    db, state_db = db_connect("STATE_DB")
    temps = {}
    invalid = []
    temp_max = state.setdefault("temp_max", {})
    for key in db.keys(state_db, "TEMPERATURE_INFO|*") or []:
        key = _s(key)
        entry = db_entry(db, state_db, key)
        name = key.split("|", 1)[1]
        temps[name] = entry.get("temperature")
        try:
            value = float(entry.get("temperature"))
            temp_max[name] = max(value, temp_max.get(name, value))
        except (TypeError, ValueError):
            value = None
        # Limite <= 0 ou N/A e invalido (ex.: PSU0 do DM4820 informa high 0.0 e fica em
        # Warning o tempo todo); nesse caso o warning_status nao e confiavel.
        high = to_float(entry.get("high_threshold"))
        crit = to_float(entry.get("critical_high_threshold"))
        if high is None or high <= 0:
            invalid.append(name)
            if value is not None and crit is not None and crit > 0 and value >= crit:
                fails.append("Temperatura critica: {} = {} (crit {})".format(name, value, crit))
        elif entry.get("warning_status") == "True":
            fails.append("Temperatura em alarme: {} = {} (high {}, crit {})".format(
                name, entry.get("temperature"), entry.get("high_threshold"),
                entry.get("critical_high_threshold")))
    data["temperature"] = temps
    data["temp_invalid_threshold"] = invalid
    data["temp_max"] = temp_max

    # FAN: diferente da PSU, todas as gavetas sao obrigatorias. Toda ventoinha que a
    # plataforma lista (DM4820: 4 gavetas x 2 rotores) tem de estar presente e OK.
    fans = {}
    absent = []
    for key in sorted(db.keys(state_db, "FAN_INFO|*") or []):
        key = _s(key)
        entry = db_entry(db, state_db, key)
        name = key.split("|", 1)[1]
        fans[name] = {"presence": entry.get("presence"), "status": entry.get("status"),
                      "speed": entry.get("speed"), "direction": entry.get("direction")}
        if str(entry.get("presence")).lower() != "true":
            absent.append(name)
        elif str(entry.get("status")).lower() != "true":
            fails.append("{} com falha (speed {}, status {})".format(name, entry.get("speed"), entry.get("status")))
    if not fans:
        fails.append("Nenhum fan informado pela plataforma (FAN_INFO vazio)")
    elif absent:
        fails.append("Fan ausente: {}".format(", ".join(absent)))
    data["fan"] = fans

    # Segunda opiniao da plataforma (precisa de root, o script roda com sudo)
    health_fails, data["system_health"] = check_system_health()
    fails += health_fails

    # PSU: o burn-in aceita uma ou duas fontes, mas toda fonte presente tem de estar OK.
    # Fonte encaixada sem alimentacao reprova: no setup ela deve ser alimentada ou retirada.
    psus = {}
    present = 0
    for key in sorted(db.keys(state_db, "PSU_INFO|*") or []):
        key = _s(key)
        entry = db_entry(db, state_db, key)
        name = key.split("|", 1)[1]
        is_present = str(entry.get("presence")).lower() == "true"
        is_ok = str(entry.get("status")).lower() == "true"
        psus[name] = {"presence": is_present, "status": is_ok,
                      "voltage_in": entry.get("voltage_in(V)"), "power_out": entry.get("power_out(W)")}
        if not is_present:
            continue
        present += 1
        if not is_ok:
            vin = to_float(entry.get("voltage_in(V)"))
            if vin is None or vin <= 0:
                # TEMPORARIO: fonte sem alimentacao liberada para o teste do reboot da licenca
                print("AVISO (TEMPORARIO): {} presente sem alimentacao ignorada".format(name))
            elif False:
                fails.append("{} presente sem alimentacao (Vin {} V): alimentar ou retirar a fonte".format(
                    name, entry.get("voltage_in(V)")))
            else:
                fails.append("{} com falha (Vin {} V, Vout {} V, Pout {} W)".format(
                    name, entry.get("voltage_in(V)"), entry.get("voltage_out(V)"), entry.get("power_out(W)")))
    if present == 0:
        fails.append("Nenhuma PSU presente")
    data["psu"] = psus

    # Syslog desde o inicio do teste. No pre-teste nao: o log ainda tem o ruido do ZTP e do
    # boot, que vai para o resumo do pre-burn-in (prelog).
    if precheck:
        return data, fails

    # Queda de link entre dois ciclos: o link pode ter voltado antes do health olhar, mas o
    # orchagent registra cada mudanca no syslog
    # Horarios no relogio da jiga (o mesmo dos motivos no resumo), quando a hora dela veio
    offset = (time.time() - ref_time) if ref_time else 0
    flaps = link_flaps(state.get("log_start", state["start_time"]), state["ports"], offset)
    data["link_flaps"] = flaps
    if flaps:
        fails.append("Link caiu: " + ", ".join("{} {}x ({})".format(
            panel_name(port), len(times), ", ".join(times[:3])) for port, times in sorted(flaps.items())))

    levels, hits = scan_syslog(state.get("log_start", state["start_time"]))
    data["syslog_levels"] = levels
    if hits:
        # Agrupado e curto ("8x monit[N]: Unix socket ..."); as linhas completas ficam no
        # syslog do pacote. Traceback do python vem numa linha so com "#012" no lugar do \n.
        groups = {}
        for hit in hits:
            m = LEGACY_LOG_RE.match(hit)
            msg = m.group(6) if m else hit
            key = normalize_log(msg.split("#012")[0])[:140]
            groups[key] = groups.get(key, 0) + 1
        ordered = sorted(groups.items(), key=lambda kv: -kv[1])
        for key, n in ordered[:5]:
            fails.append("Syslog {}x: {}".format(n, key))
        if len(ordered) > 5:
            fails.append("Syslog: mais {} tipo(s) de mensagem ERR+ (ver syslog no pacote)".format(len(ordered) - 5))

    return data, fails


# ----------------------------------------------------------------------------------
# Relatorio
# ----------------------------------------------------------------------------------

def print_report(title, fails, extra_lines=()):
    print("")
    print("=" * 60)
    print("{}{}{}".format(BOLD, title, RESET))
    print("=" * 60)
    for line in extra_lines:
        print(line)
    for fail in fails:
        print("  {}{}{}".format(RED, fail, RESET))
    banner, color = (" FALHOU ", RED) if fails else (" PASSOU ", GREEN)
    line = "*" * 60
    print("{}{}{}".format(color + BOLD, line, RESET))
    print("{}{:^60}{}".format(color + BOLD, banner, RESET))
    print("{}{}{}".format(color + BOLD, line, RESET))


def require_state():
    state = load_state()
    if state is None:
        raise RuntimeError("Estado do burn-in nao encontrado ({}). Rode 'config' antes.".format(STATE_FILE))
    PORT_ALIAS.update(state.get("alias", {}))
    return state


# ----------------------------------------------------------------------------------
# Modos
# ----------------------------------------------------------------------------------

def mode_config(args):
    if os.path.exists(MONITOR_LOG):
        os.remove(MONITOR_LOG)
    config_db = config_db_connect()
    # Operacao puramente L2: remove interfaces L3 (IP), como no snake_test.
    config_db.delete_table("INTERFACE")
    cleanup_freeze(config_db)

    ports = board_ports(config_db, BOARD, args.start_port, args.end_port)
    print("Placa: {}".format(BOARDS[BOARD]["title"]))
    if not ports:
        raise RuntimeError("Nenhuma porta encontrada para o intervalo informado.")
    pairs = build_pairs(ports)
    test_ports = [p for pair in pairs for p in pair["ports"]]
    fec_off = resolve_ports(args.fec_off_ports, test_ports)

    # ACL antes das VLANs: sem ela o IPv6 do proprio SONiC entra no storm logo que o
    # par e criado e gera "received packet ... with own address as source address".
    all_ports = get_ordered_ports(config_db)
    create_no_ipv6_acl(config_db, all_ports)
    leftover, not_drained = drain_leftover_storm(config_db, all_ports)
    speeds = port_speeds(config_db, test_ports)
    fec_plan = build_fec_plan(speeds, args.fec, fec_off)
    fec_ports = [p for p in test_ports if fec_plan[p] == "rs"]
    do_config(config_db, ports, pairs, fec_plan)
    down = wait_links(test_ports, fec_plan)
    fec_wrong, fec_unknown = hw_fec_mismatch(config_db, test_ports, fec_plan)
    fec_unread = []
    if fec_ports:
        fec_unread = fec_start(config_db, fec_ports)
    elif os.path.exists(FEC_STATE_FILE):
        os.remove(FEC_STATE_FILE)

    # Baseline com o trafego parado: ponto zero de todas as contas exatas.
    state = {
        "start_time": time.time(),
        "board": BOARD,
        "boot_id": boot_id(),
        "hostname": socket.gethostname(),
        "ports": test_ports,
        "pairs": pairs,
        "count": args.count,
        "baseline": stable_baseline(test_ports),
        "excluded_rx_drp": {},
        "injected": {},
        "cycles": 0,
        "containers": docker_names(),
        "reboot_cause_start": run_cmd("show reboot-cause", timeout=60)[1].strip(),
        "temp_max": {},
        "alias": dict((p, PORT_ALIAS[p]) for p in test_ports if p in PORT_ALIAS),
        "fec": args.fec,
        "fec_error": args.fec_error or 0.0,
        "fec_ports": fec_ports,
        "speed": speeds,
    }
    injected, failed = generate_traffic(pairs, args.count, args.wait)
    state["injected"] = injected

    util, fails = check_util(test_ports)
    print("Aguardando {} s para abrir a janela do syslog...".format(LOG_SETTLE))
    time.sleep(LOG_SETTLE)
    state["log_start"] = time.time()
    save_state(state)
    fails = ["Injecao falhou em {}".format(port_label(p)) for p in failed] + fails
    if down:
        fails.insert(0, "Link DOWN apos a configuracao: {}".format(", ".join(panel_name(p) for p in down)))
    if not_drained:
        fails.insert(0, "Storm de rodada anterior nao parou: {} (reiniciar o equipamento)".format(
            ", ".join(panel_name(p) for p in not_drained)))
    if fec_wrong:
        fails.insert(0, "FEC no ASIC diferente da config ({}): {}".format(
            args.fec, ", ".join(panel_name(p) for p in fec_wrong)))
    if fec_unread:
        fails.insert(0, "Contador de FEC sem leitura no CPSS: {}".format(", ".join(panel_name(p) for p in fec_unread)))
    extra = ["Pares: {}  Portas: {}".format(len(pairs), len(test_ports))]
    if fec_ports:
        extra.append("RS-FEC em {} portas, BER pre-FEC maximo {:g}".format(len(fec_ports), state["fec_error"]))
    if fec_off:
        extra.append("Sem FEC por --fec_off_ports: {}".format(", ".join(panel_name(p) for p in fec_off)))
    if leftover:
        extra.append("Storm de rodada anterior encontrado e drenado em {} portas".format(len(leftover)))
    print_report("CONFIG DO BURN-IN ({})".format(BOARDS[BOARD]["title"]), fails, extra)
    return {"mode": "config", "board": BOARD, "pass": not fails, "fails": fails, "pairs": len(pairs), "util": util,
            "leftover_storm": [panel_name(p) for p in leftover],
            "fec": args.fec, "fec_hw_unknown": [panel_name(p) for p in fec_unknown]}


def mode_traffic(args):
    state = require_state()
    injected, failed = generate_traffic(state["pairs"], args.count, args.wait)
    for vid, n in injected.items():
        state["injected"][vid] = state["injected"].get(vid, 0) + n
    save_state(state)
    util, fails = check_util(state["ports"])
    fails = ["Injecao falhou em {}".format(port_label(p)) for p in failed] + fails
    print_report("INJECAO DE TRAFEGO", fails)
    return {"mode": "traffic", "pass": not fails, "fails": fails, "util": util}


def mode_verify(args, show=True):
    # Checagem sem parar o trafego: reboot, utilizacao e contadores de erro.
    state = require_state()
    fails = check_reboot(state)
    util, util_fails = check_util(state["ports"], show)
    fails += util_fails
    fails += check_error_counters(state, read_counters(state["ports"]))
    result = {"mode": "verify", "elapsed": format_elapsed(time.time() - state["start_time"]), "util": util}
    extra = ["Tempo de teste: {}".format(result["elapsed"])]
    if state.get("fec") == "rs":
        result["fec"], fec_fails = check_fec(state, fec_update(config_db_connect()), args.fec_error)
        fails += fec_fails
        extra.append(fec_summary(result["fec"]))
    if show:
        print_report("VERIFICACAO (trafego ativo)", fails, extra)
    result.update({"pass": not fails, "fails": fails})
    return result


def mode_cycle(args, reseed=True):
    # Congela o storm, faz a contagem exata e (no 'cycle') ressemeia.
    state = require_state()
    mode = "cycle" if reseed else "stop"
    fails = check_reboot(state)
    if fails:
        # Sem a config (nao salva), nao ha storm para medir.
        print_report("CICLO", fails)
        return {"mode": mode, "pass": False, "fails": fails}

    config_db = config_db_connect()
    tag = "C{}".format(state["cycles"]) if reseed else "STOP"
    ports = state["ports"]

    # Utilizacao com o storm ativo, antes de congelar.
    util, util_fails = check_util(ports, show=False)
    fails += util_fails

    before = read_counters(ports)
    cleanup_freeze(config_db)
    freeze(config_db, state["pairs"], tag)
    print("Trafego congelado (regras {}*_{}). Aguardando {} s...".format(FREEZE_PREFIX, tag, args.drain))
    time.sleep(args.drain)

    # Confirma que o trafego parou (regra programada no ASIC).
    snap_a = read_counters(ports)
    time.sleep(2.5)
    snap = read_counters(ports)
    moving = []
    for port in ports:
        if snap_a.get(port) and snap.get(port):
            if snap[port]["TX_OK"] - snap_a[port]["TX_OK"] > QUIET_MAX_PKTS:
                moving.append(panel_name(port))
    if moving:
        fails.append("Trafego nao parou no congelamento: {}".format(", ".join(moving)))

    # Descartes da janela de congelamento nao contam como falha.
    for port in ports:
        if before.get(port) and snap.get(port):
            state["excluded_rx_drp"][port] = (state["excluded_rx_drp"].get(port, 0) +
                                              snap[port]["RX_DRP"] - before[port]["RX_DRP"])

    pairs_result, pair_fails = check_pair_conservation(state, tag)
    balance, wire_fails = check_wire_balance(state, snap)
    fails += pair_fails + wire_fails + check_error_counters(state, snap)
    fec_report = None
    if state.get("fec") == "rs":
        fec_report, fec_fails = check_fec(state, fec_update(config_db))
        fails += fec_fails

    if reseed:
        cleanup_freeze(config_db)
        time.sleep(3)
        injected, failed = generate_traffic(state["pairs"], state["count"], args.wait)
        state["injected"] = injected
        fails += ["Injecao falhou em {}".format(port_label(p)) for p in failed]
        _util, util_fails = check_util(ports, show=False)
        fails += ["Apos ressemear: " + f for f in util_fails]
    state["cycles"] += 1
    save_state(state)

    elapsed = format_elapsed(time.time() - state["start_time"])
    lost_total = sum((v["injected"] - v["alive"]) for v in pairs_result.values() if v["alive"] is not None)
    title = "CICLO {} (contagem exata)".format(state["cycles"]) if reseed else "PARADA FINAL (contagem exata)"
    extra = ["Tempo de teste: {}".format(elapsed), "Quadros perdidos no ciclo: {}".format(lost_total)]
    if fec_report is not None:
        extra.append(fec_summary(fec_report))
    print_report(title, fails, extra)
    result = {"mode": mode, "pass": not fails, "fails": fails, "elapsed": elapsed,
              "cycle": state["cycles"], "util": util, "pairs": pairs_result, "wire": balance}
    if fec_report is not None:
        result["fec"] = fec_report
    return result


def mode_precheck(args):
    # Antes do teste (sem estado do burn-in): relogio, temperatura, fans, PSUs e
    # system-health. Link, containers e syslog ficam para a configuracao e os ciclos.
    state = {"ports": [], "start_time": time.time(), "containers": [], "boot_id": boot_id(), "temp_max": {}}
    data, fails = check_health(state, args.ref_time, precheck=True)
    print_report("PRE-TESTE (hardware)", fails, ["Temperatura: {}".format(data.get("temperature"))])
    return {"mode": "precheck", "pass": not fails, "fails": fails, "data": data}


def mode_health(args):
    state = require_state()
    data, fails = check_health(state, args.ref_time)
    save_state(state)
    print_report("SAUDE DO EQUIPAMENTO", fails, ["Temperatura: {}".format(data.get("temperature"))])
    return {"mode": "health", "pass": not fails, "fails": fails, "data": data}


def boot_window(entries, start, end, num_ports):
    # Do inicio do kernel ate o equipamento subir por completo: "System is ready to respond"
    # e link em todas as portas (avisos do sonic-ztp), mais 1 min; no maximo PRELOG_BOOT_MAX.
    boot_ts = entries[start][0]
    ready_ts = None
    link_up = {}
    all_up_ts = None
    stop = end
    for i in range(start, end):
        ts, _level, msg, _line = entries[i]
        if ts - boot_ts > PRELOG_BOOT_MAX:
            stop = i
            break
        if ready_ts is None and "System is ready to respond" in msg:
            ready_ts = ts
        m = re.search(r"Link up detected for interface (Ethernet\d+)", msg)
        if m and m.group(1) not in link_up:
            link_up[m.group(1)] = ts
            if num_ports and len(link_up) >= num_ports and all_up_ts is None:
                all_up_ts = ts
        if ready_ts and all_up_ts and ts > max(ready_ts, all_up_ts) + 60:
            stop = i
            break
    return {"start": start, "stop": stop, "boot_ts": boot_ts, "ready_ts": ready_ts,
            "ports_up": len(link_up), "all_up_ts": all_up_ts}


def group_lines(entries, levels=None, limit=20):
    # [(quantidade, mensagem normalizada, primeira ocorrencia)] das linhas nos niveis pedidos
    counts = {}
    first = {}
    for ts, level, msg, _line in entries:
        if levels is not None and level not in levels:
            continue
        key = normalize_log(msg)
        counts[key] = counts.get(key, 0) + 1
        first.setdefault(key, ts)
    ordered = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
    return [(n, key, first[key]) for key, n in ordered]


def mode_prelog(args):
    # Antes do teste: guarda o primeiro boot pos-FT (do kernel ate subir por completo), um
    # resumo do log anterior ao burn-in e, com --clear, limpa o syslog para o teste.
    now = datetime.datetime.now()
    errors = []
    entries = list(iter_syslog(now, errors))
    if os.path.isdir(PRELOG_DIR):
        shutil.rmtree(PRELOG_DIR)
    os.makedirs(PRELOG_DIR)

    try:
        num_ports = len(board_ports(config_db_connect(), BOARD))
    except Exception:
        num_ports = 0

    # O buffer do kernel e gravado duas vezes no mesmo boot: kernels a menos de
    # BOOT_MERGE s do anterior sao o mesmo boot.
    boots = []
    for i, e in enumerate(entries):
        if "kernel:" in e[2] and "] Linux version" in e[2]:
            if not boots or e[0] - entries[boots[-1]][0] > BOOT_MERGE:
                boots.append(i)
    lines = ["RESUMO DO LOG ANTERIOR AO BURN-IN", "=" * 60]
    serial = re.search(r"Serial Number:\s*(\S+)", run_cmd("show platform summary", timeout=60)[1])
    lines.append("Equipamento: NS {}".format(serial.group(1) if serial else "?"))
    if entries:
        lines.append("Log disponivel: {} a {} ({} linhas)".format(
            format_ts(entries[0][0]), format_ts(entries[-1][0]), len(entries)))
    lines += errors

    lines.append("")
    lines.append("Boots encontrados: {}".format(len(boots)))
    for n, i in enumerate(boots, 1):
        lines.append("  {:>2}. {}".format(n, format_ts(entries[i][0])))

    result = {"mode": "prelog", "pass": True, "fails": [], "boots": [format_ts(entries[i][0]) for i in boots],
              "dir": PRELOG_DIR, "cleared": False}
    rest_start = 0
    if boots:
        end = boots[1] if len(boots) > 1 else len(entries)
        win = boot_window(entries, boots[0], end, num_ports)
        window = []
        seen = set()
        for e in entries[win["start"]:win["stop"]]:
            if e[3] not in seen:
                seen.add(e[3])
                window.append(e)
        rest_start = win["stop"]
        with open(os.path.join(PRELOG_DIR, "boot_pos_ft.log"), "w") as f:
            f.write("\n".join(e[3] for e in window) + "\n")

        lines.append("")
        lines.append("PRIMEIRO BOOT (pos-FT): {}".format(format_ts(win["boot_ts"])))
        if boots[0] > 50:
            lines.append("  ATENCAO: ha log anterior a este boot; o primeiro boot pos-FT pode ter sido"
                         " descartado pela rotacao do syslog.")
        if win["ready_ts"]:
            lines.append("  Sistema pronto (System is ready to respond): +{} s".format(
                int(win["ready_ts"] - win["boot_ts"])))
        else:
            lines.append("  Sistema pronto: NAO identificado no periodo")
        if win["all_up_ts"]:
            lines.append("  Link em todas as {} portas: +{} s".format(num_ports, int(win["all_up_ts"] - win["boot_ts"])))
        else:
            lines.append("  Link nas portas: {} de {} no periodo".format(win["ports_up"], num_ports or "?"))
        lines.append("  Linhas no periodo: {} (salvas em boot_pos_ft.log)".format(len(window)))

        lines.append("")
        lines.append("  ERR/CRIT/ALERT/EMERG no boot (agrupados):")
        for n, key, ts in group_lines(window, LOG_FAIL_LEVELS) or [(0, "nenhum", None)]:
            lines.append("    {:>5}x  {}".format(n, key) if ts else "    nenhum")
        lines.append("  WARNING no boot (agrupados):")
        for n, key, ts in group_lines(window, ("WARNING",), 15) or [(0, "nenhum", None)]:
            lines.append("    {:>5}x  {}".format(n, key) if ts else "    nenhum")
        kernel = [e for e in window if "kernel:" in e[2] and re.search(r"(?i)error|fail|warn|timeout|bug|call trace", e[2])]
        lines.append("  Kernel com erro/falha/aviso (agrupados):")
        for n, key, ts in group_lines(kernel, None, 15) or [(0, "nenhum", None)]:
            lines.append("    {:>5}x  {}".format(n, key) if ts else "    nenhum")
        platform = [e for e in window if re.search(r"\b(psud|thermalctld|xcvrd|PSU|Fan|FAN|[Tt]emperature)\b", e[2])
                    and (e[1] in LOG_FAIL_LEVELS + ("WARNING",) or e[1] is None)]
        lines.append("  Plataforma (PSU/FAN/temperatura/transceiver, WARNING ou acima):")
        for n, key, ts in group_lines(platform, None, 15) or [(0, "nenhum", None)]:
            lines.append("    {:>5}x  {}".format(n, key) if ts else "    nenhum")
        result.update({"boot_pos_ft": format_ts(win["boot_ts"]),
                       "ready_s": int(win["ready_ts"] - win["boot_ts"]) if win["ready_ts"] else None,
                       "all_ports_up_s": int(win["all_up_ts"] - win["boot_ts"]) if win["all_up_ts"] else None,
                       "boot_err_lines": sum(1 for e in window if e[1] in LOG_FAIL_LEVELS)})
    else:
        lines.append("")
        lines.append("Nenhum boot no log disponivel (o boot pos-FT foi descartado pela rotacao do syslog).")

    rest = entries[rest_start:]
    lines.append("")
    lines.append("DEPOIS DO PRIMEIRO BOOT ATE O BURN-IN ({} linhas)".format(len(rest)))
    lines.append("  ERR/CRIT/ALERT/EMERG (agrupados):")
    for n, key, ts in group_lines(rest, LOG_FAIL_LEVELS) or [(0, "nenhum", None)]:
        lines.append("    {:>5}x  {}  (primeira: {})".format(n, key, format_ts(ts)) if ts else "    nenhum")
    lines.append("  Mensagens mais frequentes:")
    for n, key, ts in group_lines(rest, None, 10) or [(0, "nenhuma", None)]:
        lines.append("    {:>6}x  {}".format(n, key) if ts else "    nenhuma")

    with open(os.path.join(PRELOG_DIR, "resumo.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))

    if args.clear:
        clear_syslog()
        result["cleared"] = True
        print("Syslog limpo para o teste.")
    return result


def mode_collect(args):
    # Empacota estado, saude, informacoes e syslog para a jiga copiar.
    state = load_state() or {}
    PORT_ALIAS.update(state.get("alias", {}))
    # Nome com o numero de serie (o hostname e 'sonic' em todos os equipamentos).
    serial = re.search(r"Serial Number:\s*(\S+)", run_cmd("show platform summary", timeout=60)[1])
    name = "burnin_{}_{}".format(serial.group(1) if serial else socket.gethostname(),
                                 time.strftime("%Y%m%d_%H%M%S"))
    out_dir = os.path.join(WORK_DIR, name)
    os.makedirs(out_dir)

    with open(os.path.join(out_dir, "info.txt"), "w") as f:
        for command, output in collect_info().items():
            f.write("#" * 80 + "\n# {}\n".format(command) + "#" * 80 + "\n" + output + "\n")
    ports = state.get("ports")
    if not ports:
        # Sem estado: as portas da placa; faltando alguma, coleta todas (a coleta nao falha).
        try:
            ports = board_ports(config_db_connect(), BOARD)
        except RuntimeError as exc:
            print("AVISO: {}".format(exc))
            ports = get_ordered_ports(config_db_connect())
    try:
        modules = collect_transceivers(ports)
        with open(os.path.join(out_dir, "transceivers.txt"), "w") as f:
            f.write("".join("{:<20} {}\n".format(port, module) for port, module in modules.items()))
    except Exception as exc:
        modules = {"erro": str(exc)}
        print("Falha ao ler os modulos durante a coleta: {}".format(exc))
    try:
        print("Lendo a adaptacao do receptor (DFE) de todas as lanes...")
        serdes_alert, serdes_errors = collect_serdes(config_db_connect(), ports, state, modules, out_dir)
    except Exception as exc:
        serdes_alert, serdes_errors = {"erro": str(exc)}, {}
        print("Falha ao ler o SerDes durante a coleta: {}".format(exc))
    fec_report = None
    if state.get("fec") == "rs":
        try:
            fec_report, _fails = check_fec(state, fec_update(config_db_connect()))
            with open(os.path.join(out_dir, "fec.txt"), "w") as f:
                f.write("RS-FEC acumulado desde o config (cpssDxChRsFecCounterGet)" + "\n" +
                        "\n".join(fec_lines(fec_report)) + "\n")
            shutil.copy(FEC_STATE_FILE, out_dir)
        except Exception as exc:
            print("Falha ao ler o FEC durante a coleta: {}".format(exc))
    if state:
        shutil.copy(STATE_FILE, out_dir)
        if os.path.exists(MONITOR_LOG):
            shutil.copy(MONITOR_LOG, out_dir)
        try:
            data, fails = check_health(state)
            with open(os.path.join(out_dir, "health.json"), "w") as f:
                json.dump({"data": data, "fails": fails}, f, indent=1, sort_keys=True)
        except Exception as exc:
            print("Falha no health durante a coleta: {}".format(exc))

    log_dir = os.path.join(out_dir, "log")
    os.makedirs(log_dir)
    for path in glob.glob(LOG_FILES):
        shutil.copy(path, log_dir)
    # Primeiro boot pos-FT e resumo do log anterior ao teste (modo prelog)
    if os.path.isdir(PRELOG_DIR):
        shutil.copytree(PRELOG_DIR, os.path.join(out_dir, "pre_burnin"))

    if args.techsupport:
        print("Gerando show techsupport (demora alguns minutos)...")
        dumps_before = set(glob.glob("/var/dump/*.tar.gz"))
        run_cmd("show techsupport", timeout=1800)
        for path in sorted(set(glob.glob("/var/dump/*.tar.gz")) - dumps_before):
            shutil.copy(path, out_dir)

    archive = out_dir + ".tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(out_dir, arcname=name)
    shutil.rmtree(out_dir)
    os.chmod(archive, 0o644)
    print("Coleta salva em {}".format(archive))
    result = {"mode": "collect", "pass": True, "fails": [], "archive": archive, "modules": modules,
              "serdes_alert": serdes_alert, "serdes_error_ports": serdes_errors}
    if fec_report is not None:
        result["fec"] = fec_report
    return result


def mode_selftest(args):
    # Somente leitura: confere se o equipamento tem o necessario para o burn-in.
    checks = []

    def add(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": str(detail)})
        tag = GREEN + " OK  " + RESET if ok else RED + "FALHA" + RESET
        print("  [{}] {:<34} {}".format(tag, name, detail))

    print("SELFTEST DO BURN-IN ({})".format(BOARDS[BOARD]["title"]))
    add("python", sys.version_info >= (3, 5), sys.version.split()[0])
    add("root (sudo)", os.geteuid() == 0, "euid {}".format(os.geteuid()))
    try:
        scapy_all = import_scapy()
        add("scapy", True, getattr(scapy_all.conf, "version", ""))
    except Exception as exc:
        add("scapy", False, exc)
    try:
        config_db = config_db_connect()
        ports = get_ordered_ports(config_db)
        indexes = sorted(int(v["index"]) for v in config_db.get_table("PORT").values())
        add("ConfigDB / tabela PORT", bool(ports), "{} portas, indice {}..{}".format(
            len(ports), indexes[0] if indexes else "-", indexes[-1] if indexes else "-"))
        expected = BOARDS[BOARD]["ports"]
        found = set(panel_name(p) for p in ports)
        missing = [name for name in expected if name not in found]
        add("portas do " + BOARDS[BOARD]["title"], not missing, "{} de {} no ConfigDB{}".format(
            len(expected) - len(missing), len(expected),
            "; faltam " + ", ".join(missing) if missing else ""))
        counters = read_counters(ports)
        add("COUNTERS_DB", ports and all(counters.values()), "{} de {} portas com contador".format(
            sum(1 for v in counters.values() if v), len(ports)))
    except Exception as exc:
        add("swsscommon/swsssdk / redis", False, exc)
    try:
        add("sonic_py_common asic_type", True, get_asic_type())
    except Exception as exc:
        add("sonic_py_common", False, exc)
    for command in ("portstat", "aclshow", "config", "show", "docker", "counterpoll"):
        path = shutil.which(command)
        add("comando " + command, path, path or "nao encontrado")
    _rc, out = run_cmd("ip -6 addr show dev eth0 scope link", timeout=10)
    add("IPv6 link-local na eth0", "fe80" in out, " ".join(out.split()))
    add("eth0 addr_gen_mode", True, read_file("/proc/sys/net/ipv6/conf/eth0/addr_gen_mode", "?"))
    add("eth0 MAC", True, read_file("/sys/class/net/eth0/address", "?"))
    rc, out = run_cmd("show ztp status", timeout=30)
    add("show ztp status", rc == 0, " ".join(out.split())[:160])
    rc, out = run_cmd("counterpoll show", timeout=30)
    add("counterpoll show", rc == 0, " ".join(out.split())[:200])
    add("syslog legivel", os.access("/var/log/syslog", os.R_OK), ", ".join(sorted(glob.glob(LOG_FILES))))
    fails = [c["check"] for c in checks if not c["ok"]]
    print_report("SELFTEST", ["Falhou: " + f for f in fails])
    return {"mode": "selftest", "pass": not fails, "fails": fails, "checks": checks}


def fec_status(result):
    # Sufixo da linha de status do monitor com o resumo do FEC (so com --fec_rs).
    return " | " + fec_summary(result["fec"]) if "fec" in result else ""


def log_monitor_round(result, ports):
    # Hora, status, falhas e contadores brutos de cada porta da rodada.
    snap = read_counters(ports)
    lines = ["{} UTC [rodando {}] {} | falhas {}{}".format(
        time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), result["elapsed"],
        "PASSOU" if result["pass"] else "FALHOU", len(result["fails"]), fec_status(result))]
    lines += ["    FALHA: " + fail for fail in result["fails"]]
    for port in ports:
        counters = snap.get(port)
        values = " ".join("{}={}".format(k, counters[k]) for k in COUNTER_FIELDS) if counters else "sem contador"
        lines.append("    {:<20} {}".format(port_label(port), values))
    lines += ["    FEC " + line for line in fec_lines(result.get("fec") or {})]
    with open(MONITOR_LOG, "a") as f:
        f.write("\n".join(lines) + "\n")


def monitor_loop(args):
    # Verifica periodicamente sem parar o trafego. Encerra com Ctrl+C.
    print("\nModo monitor: verificando a cada {}s (Ctrl+C para encerrar).".format(args.interval))
    print("Registro das rodadas: {}".format(MONITOR_LOG))
    ports = require_state()["ports"]
    ever_failed = False
    try:
        while True:
            time.sleep(args.interval)
            result = mode_verify(args, show=False)
            log_monitor_round(result, ports)
            ever_failed = ever_failed or not result["pass"]
            status = GREEN + BOLD + "PASSOU" + RESET if result["pass"] else RED + BOLD + "FALHOU" + RESET
            print("[rodando {}] status: {} | falhas {}{}".format(
                result["elapsed"], status, len(result["fails"]), fec_status(result)))
            for fail in result["fails"]:
                print("    {}{}{}".format(RED, fail, RESET))
    except KeyboardInterrupt:
        mode_verify(args)
        if ever_failed:
            print("{}(houve reprovacao em pelo menos uma rodada){}".format(RED, RESET))


def parse_args():
    parser = argparse.ArgumentParser(
        description="Burn-in do DM4820 (32CX/48VS): pares em VLANs isoladas com storm e verificacao.")
    parser.add_argument("mode", choices=["config", "traffic", "verify", "cycle", "stop",
                                         "health", "precheck", "prelog", "collect", "selftest"])
    parser.add_argument("start_port", nargs="?", type=int, default=None,
                        help="porta inicial (1-based). Default: primeira porta.")
    parser.add_argument("end_port", nargs="?", type=int, default=None,
                        help="porta final (1-based). Default: ultima porta.")
    parser.add_argument("--board", choices=sorted(BOARDS), default=None,
                        help="placa: 32cx (default) ou 48vs. Depois do config vale a do estado.")
    parser.add_argument("--count", type=int, default=200, help="quadros injetados por porta (default 200).")
    parser.add_argument("--wait", type=int, default=5, help="espera apos a injecao (default 5 s).")
    parser.add_argument("--drain", type=int, default=15, help="espera apos o congelamento (default 15 s).")
    parser.add_argument("--monitor", action="store_true", help="verifica periodicamente (config/verify).")
    parser.add_argument("--interval", type=int, default=60, help="intervalo do monitor (default 60 s).")
    parser.add_argument("--techsupport", action="store_true", help="collect: inclui o show techsupport.")
    parser.add_argument("--clear", action="store_true", help="prelog: limpa o syslog depois do resumo.")
    parser.add_argument("--ref-time", type=float, default=None,
                        help="health: hora da jiga (epoch) para conferir o relogio do equipamento.")
    fec = parser.add_mutually_exclusive_group()
    fec.add_argument("--fec_rs", dest="fec", action="store_const", const="rs",
                     help="config: RS-FEC nas portas de 25G ou mais, com os erros do FEC monitorados.")
    fec.add_argument("--fec_none", "--none", dest="fec", action="store_const", const="none",
                     help="config: portas sem FEC (default).")
    parser.set_defaults(fec="none")
    parser.add_argument("--fec_error", type=float, default=None,
                        help="com --fec_rs: BER pre-FEC maximo (ex.: 1e-12; default 0 = nenhum erro corrigido).")
    parser.add_argument("--fec_off_ports", default="",
                        help="config com --fec_rs: portas sem FEC, separadas por virgula (ex.: C2,C17).")
    args = parser.parse_args()
    args.fec_off_ports = [n.strip() for n in args.fec_off_ports.split(",") if n.strip()]
    if args.fec_off_ports and (args.mode != "config" or args.fec != "rs"):
        parser.error("--fec_off_ports so vale no config com --fec_rs")
    if args.fec_error is not None and args.fec_error < 0:
        parser.error("--fec_error nao pode ser negativo")
    if args.mode == "config" and args.fec_error is not None and args.fec != "rs":
        parser.error("--fec_error so vale com --fec_rs")
    return args


def select_board(args):
    # config: --board (ou o default). Modos que usam o estado: a placa do estado (estado
    # antigo sem a chave = 32cx), e --board diferente dela e erro. Demais modos (precheck,
    # prelog, selftest, collect sem estado): --board, senao a do estado, senao o default.
    global BOARD
    if args.mode == "config":
        BOARD = args.board or DEFAULT_BOARD
        return
    state = load_state()
    state_board = state.get("board", DEFAULT_BOARD) if state else None
    if args.mode in ("traffic", "verify", "cycle", "stop", "health") and state_board:
        if args.board and args.board != state_board:
            raise RuntimeError("Estado do burn-in e da placa {}, nao {}: rode o config de novo.".format(
                state_board, args.board))
        BOARD = state_board
    elif args.mode == "collect" and state_board:
        BOARD = state_board
    else:
        BOARD = args.board or state_board or DEFAULT_BOARD


def main():
    args = parse_args()
    modes = {
        "config": mode_config,
        "traffic": mode_traffic,
        "verify": mode_verify,
        "cycle": mode_cycle,
        "stop": lambda a: mode_cycle(a, reseed=False),
        "health": mode_health,
        "precheck": mode_precheck,
        "prelog": mode_prelog,
        "collect": mode_collect,
        "selftest": mode_selftest,
    }
    try:
        select_board(args)
        result = modes[args.mode](args)
    except Exception as exc:
        print("{}ERRO: {}{}".format(RED, exc, RESET))
        emit_json({"mode": args.mode, "pass": False, "error": str(exc), "fails": [str(exc)]})
        sys.exit(2)

    emit_json(result)
    if args.monitor and args.mode in ("config", "verify"):
        monitor_loop(args)
        return
    sys.exit(0 if result.get("pass") else 1)


if __name__ == "__main__":
    main()
