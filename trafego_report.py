#!/usr/bin/env python3
"""
Relatorio dos testes de trafego e PRBS do DM4820 48VS (pd4302) a partir do log
do Tera Term (US-40768: TK-113004, 113000, 113001 e 113003).

O que le do log:
    - Resumo da placa que o teste.lua imprime no boot ("--- RESUMO (copiar daqui) ---")
    - Cobra do config_anatel_marvell ("Anatel snake: ...") e a conferencia do RS-FEC
    - Tabelas do eq.marvell:check_wirespeed ("Checking Switch Port Rate")
    - Verificacao dos contadores (print_counters GET_PORT_ERR e GET_FEC por porta)
    - Leituras do "dbg link prbs show" (tabela Interface | Lane | ...)
    - Reinicios da placa ("Welcome to pd4301_ft!")

Relatorios do testset (Viavi MTS 5800, baixados com mts_relatorios.py) na pasta
report/ ao lado do log: o manual (<porta>.report_<data>.pdf + .cdm.json) e o
automatico (<porta>_AutoReport<data>BASE.pdf, so PDF; le o texto com PyMuPDF).
Vale o relatorio da porta cujo teste comecou junto com o log; o ultimo e o
resultado final, os anteriores mostram TX x RX durante o teste. O MTS nao diz
em qual placa cada porta estava: com --porta N fica so a porta N.

Gera, na pasta atual:
    <log>             copia do log (vem do teraterm5 se nao estiver aqui)
    <log>_report.html relatorio, com botao para copiar o resumo para o Yodiz
    <log>.zip         log + relatorio (+ relatorio final do Viavi), para a task

Uso:
    trafego_report.py <arquivo.log> [--porta N] [--viavi DIR] [--sem-abrir]
        --porta N   porta do MTS ligada nesta placa (1, 2...); sem isso mostra todas
        --viavi DIR pasta dos relatorios do MTS (default: report/ ao lado do log)
"""

import html
import unicodedata
import json
import os
import re
import shutil
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

TERATERM_DIR = Path(r'C:\Users\humberto.kramm\AppData\Local\teraterm5')

TS_RE = re.compile(r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d{3}\]\s?(.*)$')

BOOT_RE = re.compile(r'Welcome to pd4301_ft')
RESUMO_INI = '--- RESUMO (copiar daqui) ---'
RESUMO_FIM = '--- fim ---'
SNAKE_RE = re.compile(r'Anatel snake:\s*(.*)')
RSFEC_RE = re.compile(r'(RS-FEC nas SFP \S+: \d+ de \d+.*)')
RATE_HDR = 'Checking Switch Port Rate'
RATE_ROW = re.compile(
    r'^\[(\w+)\]\s*\|\s*([^|]+?)\s*\|\s*(\d+/\d+)\s*\|\s*([\d.]+)\s*\((\d+)%\)\s*\|'
    r'\s*([\d.]+)\s*\((\d+)%\)\s*\|\s*(\d+)')
CNT_PORT = re.compile(r'#{3,}\s*PORT\s+(\d+)\s*#+')
CNT_ROW = re.compile(r'^\[(\w+)\]\s+(\w+):\s*(\S+)\s*$')
PRBS_HDR = re.compile(r'^Interface\s*\|\s*Lane\s*\|\s*Polynomial')
PRBS_ROW = re.compile(
    r'^(\d+/\d+)\s*\|\s*(\d+)\s*\|\s*(\S+)\s*\|\s*(\S+)\s*\|\s*(\S+)\s*\|\s*(0x[0-9A-Fa-f]+)\s*\|\s*(\S+)')
PRBS_START = re.compile(r'PRBS31 iniciado em|dbg link prbs interface ethernet .* polynomial')
# eq.marvell:ft_storm_check(): le e zera (leitura destrutiva) os contadores
STORM_SEC = 'Checking switch error counters status'
STORM_ERR = re.compile(r'Checking (fec )?error counter \[(\d+)\]\.\.\. \[(\w+)\] \[(\d+)\]')
STORM_RESP = re.compile(r'RESPOSTA\(\S*ft_storm_check\):\s*(\S+)')
STORM_FAIL = re.compile(r'Failure on front panel port (.*)')
# Inventario do menu SFP.I: Porta Perfil EEPROM Vendor PN SN Data Checksum
INV_HDR = '=== Inventario SFP'
INV_ROW = re.compile(r'^(\d+)\s+\S+\s+(\S+)\s+.*?\s(\S+)\s+(\d{6})\s+\S+\s*$')
# Leitura silenciosa que so zera os contadores (check_error_counters com verbose false)
CLEAR_RE = re.compile(r'check_error_counters\(\s*0\s*,\s*false|CONTADORES ZERADOS')

# Contadores do GET_FEC (marvell_utils_defines.lua); o resto e GET_PORT_ERR
FEC_NAMES = {'correctedFecCodeword', 'uncorrectedFecCodeword', 'correctFecCodeword',
             'total_cw_received'}
INFO_NAMES = {'correctFecCodeword', 'total_cw_received'}
PORT_ERR_NAMES = {'badPktsRcv', 'badFcRcv', 'brdcPktsSent', 'badOctetsRcv', 'fragmentsPkts',
                  'unrecogMacCntrRcv', 'lateCollisions', 'excessiveCollisions', 'undersizePkts',
                  'collisions', 'badCrc', 'dropEvents', 'macTransmitErr', 'multiplePktsSent',
                  'macRcvError', 'jabberPkts'}
CNT_NAMES = FEC_NAMES | PORT_ERR_NAMES | {'result'}

QSFP_PORTS = (48, 52, 56, 64, 68, 72, 76, 80)
BER_LIMIT = 1e-5
GAP_S = 120          # sem leitura de taxa por mais que isso = intervalo


def ts_of(s):
    return datetime.strptime(s, '%Y-%m-%d %H:%M:%S')


def fmt_dt(d):
    return d.strftime('%d/%m/%Y %H:%M:%S') if d else '-'


def fmt_dur(a, b):
    if not a or not b:
        return '-'
    s = int((b - a).total_seconds())
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return (f'{d}d ' if d else '') + f'{h}h{m:02d}min'


def pl(n, um, varios):
    return f'{n} {um if n == 1 else varios}'


def port_label(p):
    n = int(p.split('/')[1])
    if n < 48:
        return f'SFP {n + 1}'
    if n in QSFP_PORTS:
        return f'QSFP {QSFP_PORTS.index(n) + 1}'
    return p


def new_segment(boot_ts):
    return {'boot': boot_ts, 'resumo': [], 'snake': [], 'rsfec': [], 'reads': [],
            'cnt': [], 'prbs_start': [], 'prbs': [], 'storm': [], 'clears': [], 'inv': {},
            'last_ts': boot_ts}


# ── Parse ──────────────────────────────────────────────────────────────────────

def parse(fp):
    segs = [new_segment(None)]
    seg = segs[0]
    in_resumo = False
    in_inv = False       # inventario SFP em curso
    read = None          # tabela de taxa em curso
    prbs = None          # tabela de PRBS em curso
    cnt_port = None      # porta da verificacao de contadores em curso
    cnt_snap = None
    storm = None         # bloco do ft_storm_check em curso

    with open(fp, encoding='utf-8', errors='replace') as f:
        for raw in f:
            m = TS_RE.match(raw.rstrip('\r\n'))
            if not m:
                continue
            ts = ts_of(m.group(1))
            line = m.group(2).rstrip()
            seg['last_ts'] = ts

            if BOOT_RE.search(line):
                seg = new_segment(ts)
                segs.append(seg)
                in_resumo = False
                read = prbs = cnt_snap = storm = None
                cnt_port = None
                continue

            # ft_storm_check: secao de contadores ate a RESPOSTA
            if CLEAR_RE.search(line) and 'ft_storm_check' not in line:
                if not seg['clears'] or (ts - seg['clears'][-1]).total_seconds() > 5:
                    seg['clears'].append(ts)
                continue
            if STORM_SEC in line:
                storm = {'ts': ts, 'errs': [], 'fail': None, 'resp': None}
                continue
            if storm is not None:
                mse = STORM_ERR.search(line)
                if mse:
                    fec, port, name, val = mse.groups()
                    storm['errs'].append((int(port), name, int(val), bool(fec)))
                    continue
                msf = STORM_FAIL.search(line)
                if msf:
                    storm['fail'] = msf.group(1).strip()
                    continue
                msr = STORM_RESP.search(line)
                if msr:
                    storm['resp'] = msr.group(1)
                    storm['end'] = ts
                    seg['storm'].append(storm)
                    storm = None
                    continue

            if INV_HDR in line:
                in_inv = True
                continue
            if in_inv:
                mi = INV_ROW.match(line)
                if mi:
                    seg['inv'][int(mi.group(1))] = (mi.group(2), mi.group(3))
                    continue
                if line.startswith('---') or line.startswith('==='):
                    in_inv = False

            if line.startswith(RESUMO_INI):
                in_resumo = True
                seg['resumo'] = []
                continue
            if in_resumo:
                if line.startswith(RESUMO_FIM):
                    in_resumo = False
                elif line.strip():
                    seg['resumo'].append(line.strip())
                continue

            ms = SNAKE_RE.search(line)
            if ms:
                seg['snake'].append((ts, ms.group(1).strip()))
                continue
            mr = RSFEC_RE.search(line)
            if mr:
                seg['rsfec'].append((ts, mr.group(1).strip()))
                continue

            # Tabela do check_wirespeed
            if RATE_HDR in line:
                read = {'ts': ts, 'rows': {}}
                seg['reads'].append(read)
                continue
            mrow = RATE_ROW.match(line)
            if mrow and read is not None:
                tag, front, port, tx, txp, rx, rxp, mn = mrow.groups()
                read['rows'][port] = {'ok': tag.upper() == 'OK', 'front': front,
                                      'tx': float(tx), 'txp': int(txp),
                                      'rx': float(rx), 'rxp': int(rxp), 'min': int(mn)}
                continue

            # Leitura do PRBS
            if PRBS_START.search(line) and 'show' not in line:
                seg['prbs_start'].append(ts)
                continue
            if PRBS_HDR.match(line):
                prbs = {'ts': ts, 'rows': []}
                seg['prbs'].append(prbs)
                continue
            mp = PRBS_ROW.match(line)
            if mp and prbs is not None:
                port, lane, _poly, status, lock, err, ber = mp.groups()
                prbs['rows'].append({'port': port, 'lane': int(lane), 'status': status,
                                     'lock': lock, 'err': int(err, 16), 'err_hex': err,
                                     'ber': ber})
                continue

            # Verificacao dos contadores
            mc = CNT_PORT.search(line)
            if mc:
                p = int(mc.group(1))
                gap = cnt_snap and (ts - cnt_snap['last']).total_seconds() > GAP_S
                if cnt_snap is None or gap or (cnt_port is not None and p <= cnt_port):
                    cnt_snap = {'ts': ts, 'last': ts, 'ports': {}}
                    seg['cnt'].append(cnt_snap)
                cnt_port = p
                cnt_snap['ports'][p] = {}
                cnt_snap['last'] = ts
                continue
            mcr = CNT_ROW.match(line)
            if mcr and cnt_snap is not None and cnt_port is not None and mcr.group(2) in CNT_NAMES:
                tag, name, val = mcr.groups()
                cnt_snap['ports'][cnt_port][name] = (tag, val)
                cnt_snap['last'] = ts
                continue

    return [s for s in segs if s['boot'] or s['reads'] or s['prbs'] or s['cnt'] or s['storm']]


# ── Analise ────────────────────────────────────────────────────────────────────

def parse_desde(txt, segs):
    """'2026-12-09 14:37:56', '[2026-12-09 14:37:56.205]' ou so '14:37:56' (dia do log)."""
    t = txt.strip().strip('[]').split('.')[0].strip()
    for f in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M'):
        try:
            return datetime.strptime(t, f)
        except ValueError:
            pass
    for f in ('%H:%M:%S', '%H:%M'):
        try:
            h = datetime.strptime(t, f).time()
        except ValueError:
            continue
        dia = next((s['last_ts'] for s in segs if s['last_ts']), None)
        if dia is None:
            break
        return datetime.combine(dia.date(), h)
    raise ValueError(f'--desde invalido: {txt}')


def apply_desde(segs, desde):
    """Descarta as leituras que comecam antes de 'desde' (configuracao errada no
    inicio do teste, por exemplo). Resumo, inventario e cobra continuam.

    O ft_storm_check zera os contadores ao ler, entao o ultimo antes do corte
    vira uma limpeza: a primeira leitura depois dele continua valendo."""
    for seg in segs:
        antes = [x for x in seg['storm'] if x['ts'] < desde]
        seg['storm'] = [x for x in seg['storm'] if x['ts'] >= desde]
        if antes:
            seg['clears'].append(antes[-1]['end'])
        for k in ('reads', 'prbs', 'cnt'):
            seg[k] = [x for x in seg[k] if x['ts'] >= desde]
        seg['prbs_start'] = [t for t in seg['prbs_start'] if t >= desde]
        seg['desde'] = desde


def analyze_traffic(seg):
    reads = [r for r in seg['reads'] if r['rows']]
    if not reads:
        return None
    ports = {}
    for r in reads:
        for p, v in r['rows'].items():
            st = ports.setdefault(p, {'front': v['front'], 'n': 0, 'fail': 0, 'fail_ts': [],
                                      'tx': [], 'rx': [], 'pct': []})
            st['n'] += 1
            st['tx'].append(v['tx'])
            st['rx'].append(v['rx'])
            st['pct'].append(min(v['txp'], v['rxp']))
            if not v['ok']:
                st['fail'] += 1
                st['fail_ts'].append(r['ts'])
    fail_reads = [r for r in reads if any(not v['ok'] for v in r['rows'].values())]
    nports = max(len(r['rows']) for r in reads)
    short = [r for r in reads if len(r['rows']) < nports]
    gaps = []
    for a, b in zip(reads, reads[1:]):
        if (b['ts'] - a['ts']).total_seconds() > GAP_S:
            gaps.append((a['ts'], b['ts']))
    order = sorted(ports, key=lambda p: int(p.split('/')[1]))
    return {'reads': reads, 'first': reads[0]['ts'], 'last': reads[-1]['ts'],
            'ports': ports, 'order': order, 'fail_reads': fail_reads, 'nports': nports,
            'short': short, 'gaps': gaps, 'min_rate': reads[0]['rows'][order[0]]['min']}


def cnt_value(v):
    try:
        return int(v)
    except ValueError:
        return None


def analyze_counters(snap):
    """Portas com erro, status ruins e contas de FEC de uma leitura."""
    err_ports, bad_status, fec = [], [], []
    for p in sorted(snap['ports']):
        c = snap['ports'][p]
        errs = []
        for name, (tag, val) in c.items():
            n = cnt_value(val)
            if name == 'result':
                continue
            # CW corrigido e normal com RS-FEC: vale o BER, nao a contagem
            if name not in INFO_NAMES and name != 'correctedFecCodeword' and n:
                errs.append(f'{name}={n}')
        res = [val for name, (tag, val) in c.items() if name == 'result']
        if any(r not in ('GT_OK', 'GT_NOT_SUPPORTED') for r in res):
            bad_status.append(f'{p}: ' + ', '.join(res))
        if errs:
            err_ports.append((p, errs))
        corr = cnt_value(c.get('correctedFecCodeword', ('', ''))[1])
        unc = cnt_value(c.get('uncorrectedFecCodeword', ('', ''))[1])
        tot = cnt_value(c.get('total_cw_received', ('', ''))[1])
        if tot:
            ratio = (corr or 0) / tot
            lower = ratio / 5280
            fec.append({'port': p, 'corr': corr or 0, 'unc': unc or 0, 'tot': tot,
                        'ratio': ratio, 'lower': lower, 'typ': lower * 5.5})
    return {'err_ports': err_ports, 'bad_status': bad_status, 'fec': fec,
            'n': len(snap['ports'])}


def analyze_prbs(seg):
    reads = [r for r in seg['prbs'] if r['rows']]
    if not reads:
        return None
    lanes = max(len(r['rows']) for r in reads)
    acc = {}
    per_read = []
    for r in reads:
        bad = [x for x in r['rows'] if x['status'] != 'Passed' or x['err'] != 0]
        per_read.append(bad)
        for x in bad:
            k = (x['port'], x['lane'])
            a = acc.setdefault(k, {'n': 0, 'last': None, 'max_err': 0, 'status': set()})
            a['n'] += 1
            a['last'] = r['ts']
            a['max_err'] = max(a['max_err'], x['err'])
            a['status'].add(x['status'])
    short = [r for r in reads if len(r['rows']) < lanes]
    start = seg['prbs_start'][-1] if seg['prbs_start'] else None
    if start and start > reads[0]['ts']:
        start = seg['prbs_start'][0]
    return {'reads': reads, 'lanes': lanes, 'acc': acc, 'per_read': per_read,
            'short': short, 'start': start, 'first': reads[0]['ts'], 'last': reads[-1]['ts']}


# ── Testset (Viavi MTS 5800) ───────────────────────────────────────────────────

# (bloco do .cdm.json, campo, rotulo no PDF). Perda de padrao vai a parte: o
# desligamento do trafego antes do relatorio sempre gera uma.
VIAVI_ERROS = [
    ('interfaceSignal', 'signalLosses', 'Signal Losses'),
    ('interfaceSignal', 'signalLossSec', 'Signal Loss Seconds'),
    ('interfaceSignal', 'syncLossSec', 'Sync Loss Seconds'),
    ('interfaceSignal', 'linkLossSec', 'Link Loss Seconds'),
    ('interfaceSignal', 'localFaultSec', 'Local Fault Seconds'),
    ('interfaceSignal', 'remoteFaultSec', 'Remote Fault Seconds'),
    ('ethernetBertStats', 'bitErrors', 'Bit Errors'),
    ('ethernetBertStats', 'bitErroredSec', 'Bit Errored Seconds'),
    ('ethernetRsFecStats', 'uncorrCwErrors', 'Uncorr. CW Errors'),
    ('ethernetPcsStats', 'pcsBlockErrors', 'PCS Block Errors'),
    ('ethernetErrorStats', 'fcsErroredFrames', 'FCS Errored Frames'),
    ('ethernetErrorStats', 'erroredFrames', 'Errored Frames'),
    ('ethernetErrorStats', 'erroredSecond', 'Errored Second'),
    ('ethernetErrorStats', 'severelyErroredSecond', 'Severely Errored Second'),
]
VIAVI_OUTROS = [   # (chave, bloco, campo, rotulo no PDF)
    ('tx', 'ethernetL2LinkCounts', 'transmittedFrames', 'Transmitted Frames'),
    ('rx', 'ethernetL2LinkCounts', 'receivedFrames', 'Received Frames'),
    ('plos', 'ethernetBertStats', 'patternLosses', 'Pattern Losses'),
    ('util', 'ethernetL2LinkStats', 'totalUtilAveragePct', 'Total Util %, Average'),
    ('util_cur', 'ethernetL2LinkStats', 'totalUtilCurrentPct', 'Total Util %, Current'),
    ('frame', 'ethernetL2LinkStats', 'frameSizeAverageBytes', 'Frame Size, Average'),
]
VIAVI_PORTA = re.compile(r'^Port (\d+): (.*?) Test Report')
VIAVI_ARQ = re.compile(r'^E-(\d+)_')
VIAVI_JANELA_S = 1800   # o teste do MTS pode comecar ate 30 min antes do log


def num(s):
    try:
        f = float(str(s).replace(',', ''))
    except ValueError:
        return None
    return int(f) if f.is_integer() else f


def viavi_json(fp):
    d = json.load(open(fp, encoding='utf-8'))
    t = d['tests'][0]
    r = t['results']['data']
    m = VIAVI_PORTA.match(r.get('title', ''))
    v = {'arq': fp, 'porta': int(m.group(1)) if m else None, 'teste': m.group(2) if m else '',
         'ts': datetime.fromisoformat(r['summaryTime']['currentDateTime']),
         'dur': int(r['summaryTime']['testElapsedTimeSec']),
         'res': r.get('summaryStatus', {}).get('summary', ''),
         'sfp': t.get('configuration', {}).get('connectorSfp', {}).get('vendorSn', ''),
         'erros': {}}
    for k, b, c, _ in VIAVI_OUTROS:
        v[k] = num(r.get(b, {}).get(c, ''))
    for b, c, rot in VIAVI_ERROS:
        n = num(r.get(b, {}).get(c, '0'))
        if n:
            v['erros'][rot] = n
    return v


def viavi_pdf(fp):
    import fitz      # PyMuPDF
    linhas = []
    with fitz.open(fp) as doc:
        for p in doc:
            linhas += [l.strip() for l in p.get_text().splitlines()]
    par = {}
    for a, b in zip(linhas, linhas[1:]):
        par.setdefault(a, b)    # o primeiro: L2 Link Stats vem antes do Filter Stats
    m = next((VIAVI_PORTA.match(l) for l in linhas[:5] if VIAVI_PORTA.match(l)), None)
    h, mi, s = (int(x) for x in re.findall(r'\d+', par.get('Test Elapsed Time', '0h0m0s'))[-3:])
    v = {'arq': fp, 'porta': int(m.group(1)) if m else None, 'teste': m.group(2) if m else '',
         'ts': datetime.strptime(par['Current Date'] + ' ' + par['Current Time'],
                                 '%m/%d/%Y %H:%M:%S'),     # data americana
         'dur': h * 3600 + mi * 60 + s,
         'res': par.get('Summary', ''), 'sfp': '', 'erros': {}}
    for k, _, _, rot in VIAVI_OUTROS:
        v[k] = num(par.get(rot, ''))
    for _, _, rot in VIAVI_ERROS:
        n = num(par.get(rot, '0'))
        if n:
            v['erros'][rot] = n
    return v


def viavi_carrega(pasta):
    """Todos os relatorios de porta da pasta (o do GNSS nao e porta)."""
    out, avisos = [], []
    if not pasta or not pasta.is_dir():
        return out, avisos
    for fp in sorted(pasta.iterdir()):
        n = fp.name
        if not VIAVI_ARQ.match(n):
            continue
        try:
            if n.endswith('.cdm.json'):
                v = viavi_json(fp)
                v['pdf'] = fp.with_name(n[:-len('.cdm.json')] + '.pdf')
            elif n.endswith('.pdf') and not fp.with_name(n[:-4] + '.cdm.json').exists():
                v = viavi_pdf(fp)
                v['pdf'] = fp
            else:
                continue
        except ImportError:
            avisos.append('PyMuPDF (fitz) não instalado: relatórios automáticos do Viavi ignorados.')
            continue
        except (KeyError, ValueError, json.JSONDecodeError) as ex:
            avisos.append(f'{n}: não consegui ler ({ex}).')
            continue
        if v['porta'] is None:
            v['porta'] = int(VIAVI_ARQ.match(n).group(1))
        v['inicio'] = v['ts'] - timedelta(seconds=v['dur'])
        out.append(v)
    return out, sorted(set(avisos))


def viavi_do_segmento(rels, seg, tr, porta=None):
    """Por porta: relatorios cujo teste comecou junto com este segmento do log."""
    ini = seg['boot'] or tr['first']
    por = {}
    for v in rels:
        if porta and v['porta'] != porta:
            continue
        if (ini - v['inicio']).total_seconds() > VIAVI_JANELA_S or v['inicio'] > tr['last']:
            continue
        por.setdefault(v['porta'], []).append(v)
    for p in por:
        lst = sorted(por[p], key=lambda v: v['ts'])
        # relatorio automatico gerado depois de parar o teste: mesmo TX do anterior,
        # so o tempo e a carga media mudam. Fica o primeiro com aquele TX.
        por[p] = [v for i, v in enumerate(lst) if i == 0 or v['tx'] != lst[i - 1]['tx']]
    return dict(sorted(por.items()))


def viavi_analisa(lst):
    fim = lst[-1]
    parado = not fim['util_cur']           # trafego ja desligado no relatorio final
    erros = dict(fim['erros'])
    plos = fim['plos'] or 0
    if plos and not (parado and plos == 1):
        erros['Pattern Losses'] = plos
    dif = (fim['tx'] or 0) - (fim['rx'] or 0)
    rodando = [v for v in lst if v['util_cur']]
    dif_run = max((abs((v['tx'] or 0) - (v['rx'] or 0)) for v in rodando), default=None)
    perdidos = max(dif, 0)
    transito = not parado and perdidos == 1   # tráfego ligado: 1 quadro ainda no caminho
    if transito:
        perdidos = 0
    ok = not erros and perdidos == 0 and fim['res'] == 'ALL SUMMARY RESULTS OK'
    return {'fim': fim, 'parado': parado, 'erros': erros, 'dif': dif, 'perdidos': perdidos,
            'dif_run': dif_run, 'n_run': len(rodando), 'ok': ok, 'transito': transito}


def fmt_s(s):
    h, s = divmod(int(s), 3600)
    return f'{h}h{s // 60:02d}min'


def mil(n):
    return f'{n:,}'.replace(',', '.') if isinstance(n, int) else str(n)


def build_viavi_html(por, porta):
    """Linha do testset por porta, tabela dos relatorios e arquivos para o zip."""
    if not por:
        return ('<p>Testset (Viavi): ___ erros, ___ quadros perdidos, ___ B a ___%. '
                '(nenhum relatório do MTS desta janela na pasta report)</p>',
                'Testset (Viavi): sem relatorio do MTS.', None, [])
    parts, txts, oks, zipar = [], [], [], []
    for p, lst in por.items():
        a = viavi_analisa(lst)
        f = a['fim']
        nerr = sum(a['erros'].values())
        sfp = f', SFP SN {f["sfp"]}' if f['sfp'] else ''
        linha = (f'Testset (Viavi) porta {p}{sfp}: {pl(nerr, "erro", "erros")}, '
                 f'{pl(a["perdidos"], "quadro perdido", "quadros perdidos")}, '
                 f'{f["frame"]} B a {f["util"]:.1f}%, {mil(f["tx"])} quadros em {fmt_s(f["dur"])} '
                 f'(relatório de {fmt_dt(f["ts"])}).')
        nota = ''
        if a['erros']:
            nota += ' Contadores: ' + ', '.join(f'{k} = {mil(v)}' for k, v in a['erros'].items()) + '.'
        if a['dif'] < 0:
            nota += (f' RX com {mil(-a["dif"])} quadros a mais que o TX no relatório final '
                     '(aparece ao desligar o tráfego; não é perda)')
            if a['dif_run'] is not None:
                nota += (f'; com o tráfego ligado, {pl(a["n_run"], "relatório", "relatórios")} '
                         f'com |TX − RX| ≤ {a["dif_run"]}')
            nota += '.'
        elif a['transito']:
            nota += (' Relatório com o tráfego ainda ligado: TX − RX = 1 é o quadro em trânsito '
                     'na hora da leitura, não perda.')
        elif a['dif'] > 0 and a['dif_run'] is not None and not a['parado']:
            nota += ' Relatório com o tráfego ainda ligado: a diferença pode ser quadro em trânsito.'
        if a['parado'] and (f['plos'] or 0) == 1:
            nota += ' A perda de padrão do relatório final é o desligamento do tráfego.'
        parts.append(f'<p>{e(linha)}{e(nota)}</p>')
        txts.append(linha)
        oks.append(a['ok'])
        rows = [[e(v['ts'].strftime('%d/%m %H:%M:%S')), e(fmt_s(v['dur'])), e(mil(v['tx'])),
                 e(mil(v['rx'])), e(f'{(v["tx"] or 0) - (v["rx"] or 0):+,}'.replace(',', '.')),
                 e(f'{v["util_cur"]:g}%' if v['util_cur'] is not None else '-'),
                 e(', '.join(f'{k}={v2}' for k, v2 in v['erros'].items()) or '0'),
                 e(v['pdf'].name)] for v in lst]
        parts.append(f'<details><summary>Relatórios do MTS, porta {p} ({len(lst)})</summary>' +
                     table(['Data', 'Teste', 'TX', 'RX', 'TX − RX', 'Carga atual', 'Erros',
                            'Arquivo'], rows) + '</details>')
        zipar += [x for x in (f['pdf'], f['arq']) if x.exists()]
    if porta is None and len(por) > 1:
        parts.append('<p><i>O MTS não diz qual porta estava nesta placa: deixe só a linha '
                     'dela, ou rode de novo com --porta N.</i></p>')
    return '\n'.join(parts), ' '.join(txts), all(oks), sorted(set(zipar))


# ── HTML ───────────────────────────────────────────────────────────────────────

def e(s):
    return html.escape(str(s))


def table(head, rows, cls=''):
    h = ''.join(f'<th>{e(x)}</th>' for x in head)
    b = ''.join('<tr>' + ''.join(f'<td>{c}</td>' for c in r) + '</tr>' for r in rows)
    return f'<table border="1" cellpadding="1" cellspacing="1" class="{cls}"><thead><tr>{h}</tr></thead><tbody>{b}</tbody></table>'


def sci(x):
    return f'{x:.2e}'


def build_counters_html(seg, tr):
    """Primeira e ultima verificacao dos contadores do segmento."""
    snaps = seg['cnt']
    if not snaps:
        return ('<p><b>Contadores:</b> a verificação dos contadores (GET_PORT_ERR e GET_FEC) '
                'não aparece neste log.</p>'), 'Contadores: não lidos neste log.'
    parts, txt = [], []
    last = snaps[-1]
    a = analyze_counters(last)
    prev = snaps[-2]['last'] if len(snaps) > 1 else None
    janela = (f'cobre de {fmt_dt(prev)} a {fmt_dt(last["ts"])} ({fmt_dur(prev, last["ts"])})'
              if prev else 'única leitura do log: inclui a subida dos links')
    parts.append(f'<p><b>Contadores</b> ({len(snaps)} verificações; a última, em '
                 f'{fmt_dt(last["ts"])}, {janela}; {a["n"]} portas lidas):</p>')
    if a['err_ports']:
        rows = [[e(p), e(port_label(f'0/{p}')), e('; '.join(errs))] for p, errs in a['err_ports']]
        parts.append('<p>GET_PORT_ERR / FEC com contagem diferente de zero:</p>' +
                     table(['Porta lógica', 'Porta', 'Contadores'], rows))
        txt.append(f'Contadores: {pl(len(a["err_ports"]), "porta", "portas")} com contagem na última leitura.')
    else:
        parts.append('<p>GET_PORT_ERR zerado e uncorrectedFecCodeword = 0 em todas as portas lidas.</p>')
        txt.append('Contadores: GET_PORT_ERR zerado e uncorrectedFecCodeword = 0 em todas as portas.')
    if a['bad_status']:
        parts.append('<p>Resultado da chamada diferente de GT_OK: ' + e('; '.join(a['bad_status'])) + '</p>')
    if a['fec']:
        rows = []
        for x in a['fec']:
            ok = x['typ'] < BER_LIMIT and x['unc'] == 0
            rows.append([e(f'0/{x["port"]}'), e(port_label(f'0/{x["port"]}')), e(x['corr']), e(x['unc']),
                         e(x['tot']), e(sci(x['ratio'])), e(sci(x['lower'])), e(sci(x['typ'])),
                         'OK' if ok else '<b>acima</b>'])
        worst = max(a['fec'], key=lambda x: x['typ'])
        parts.append('<p>FEC (CW Error Ratio = corrigidos / total; pré-FEC BER lower = ratio / 5280; '
                     'típico = lower × 5,5):</p>' +
                     table(['Lógica', 'Porta', 'CW corrigidos', 'CW não corrigidos', 'CW total',
                            'CW Error Ratio', 'Pre-FEC BER (lower)', 'Pre-FEC BER (típico)',
                            'vs limite 10⁻⁵'], rows))
        txt.append(f'Maior pré-FEC BER típico: {sci(worst["typ"])} na 0/{worst["port"]}.')
    return '\n'.join(parts), ' '.join(txt)


def analyze_storm(seg):
    """Janela de cada ft_storm_check: desde a leitura (ou limpeza) anterior.

    A leitura sem nada antes no log inclui a subida dos links e a montagem da
    cobra, por isso e descartada. correctedFecCodeword o ft_storm_check conta
    como erro, mas com RS-FEC e esperado: vai a parte, como informacao."""
    checks = []
    prev_end = None
    clears = sorted(seg['clears'])
    for s in seg['storm']:
        cl = [c for c in clears if c < s['ts'] and (prev_end is None or c > prev_end)]
        start = cl[-1] if cl else prev_end
        port = [(p, n, v) for p, n, v, fec in s['errs'] if not fec]
        unc = [(p, n, v) for p, n, v, fec in s['errs'] if fec and n == 'uncorrectedFecCodeword']
        corr = [(p, n, v) for p, n, v, fec in s['errs'] if fec and n == 'correctedFecCodeword']
        other = [(p, n, v) for p, n, v, fec in s['errs']
                 if fec and n not in ('uncorrectedFecCodeword', 'correctedFecCodeword')]
        checks.append({'ts': s['ts'], 'end': s['end'], 'start': start, 'valid': start is not None,
                       'resp': s['resp'], 'fail_port': s['fail'], 'port': port, 'unc': unc,
                       'corr': corr, 'other': other,
                       'bad': bool(port or unc or other)})
        prev_end = s['end']
    valid = [c for c in checks if c['valid']]
    acc = {}
    for c in valid:
        for p, n, v in c['port'] + c['unc'] + c['other'] + c['corr']:
            a = acc.setdefault((p, n), {'sum': 0, 'n': 0, 'last': None})
            a['sum'] += v
            a['n'] += 1
            a['last'] = c['end']
    gaps = [(c['end'] - c['start']).total_seconds() for c in valid]
    return {'checks': checks, 'valid': valid, 'acc': acc,
            'discarded': [c for c in checks if not c['valid']],
            'first': valid[0]['start'] if valid else None,
            'last': valid[-1]['end'] if valid else None,
            'max_win': max(gaps) if gaps else 0,
            'bad': [c for c in valid if c['bad']],
            'corr_only': [c for c in valid if c['corr'] and not c['bad']]}


# Rampa sequencial azul (claro = pouco). Faixas em escala log: contagem de CW
# corrigido vai de 1 a milhares e uma escala linear apagaria as pequenas.
HEAT_FAIXAS = [(1, '#b6d5f8', '1–5'), (6, '#84b9f3', '6–20'), (21, '#519ced', '21–100'),
               (101, '#257de0', '101–1000'), (1001, '#1b64be', '1001–10⁴'),
               (10001, '#0e3d7e', '> 10⁴')]
HEAT_ESCURO = 3      # da 4a faixa em diante o texto e branco
HEAT_FALHA = '#c62828'


def heat_faixa(v):
    i = 0
    for k, (lim, _, _) in enumerate(HEAT_FAIXAS):
        if v >= lim:
            i = k
    return i


# RS(528,514): 5280 bits na linha por codeword, 5140 de dados. A taxa da linha
# e a mesma com ou sem trafego (o FEC codifica tambem os idles).
FEC_CW_BITS = 5280
FEC_DATA_BITS = 5140
FEC_CW_S_25G = 25.78125e9 / FEC_CW_BITS      # 4.882.812,5 CW/s por lane de 25G
BER_PRE_LIM = 1e-5                            # limite de referencia (100GBASE-CR4, TK-108731)
BER_POS_LIM = 1e-12


def fec_cw_s(p):
    """CW/s da porta: SFP28 25G = 1 lane, QSFP28 100G = 4 lanes."""
    return FEC_CW_S_25G * (1 if p < 48 else 4)


def build_fec_ber_table(seg, checks, portas):
    """CW total estimado e BER por modulo, somando as rodadas validas."""
    win = sum((c['end'] - c['start']).total_seconds() for c in checks)
    rows, ruins = [], 0
    for p in portas:
        corr = sum(v for c in checks for q, n, v in c['corr'] if q == p)
        unc = sum(v for c in checks for q, n, v in c['unc'] if q == p)
        total = fec_cw_s(p) * win
        ratio = corr / total if total else 0
        lower = ratio / FEC_CW_BITS
        tipico = lower * 5.5
        if unc:
            pos = f'{unc} não corrigidos ({sci(unc / total)} dos CW)'
        else:
            pos = f'< {sci(3 / (total * FEC_DATA_BITS))} (95%)'
        ok = tipico < BER_PRE_LIM and not unc
        ruins += not ok
        front = p + 1 if p < 48 else None
        inv = seg['inv'].get(front) if front else None
        rows.append([port_label(f'0/{p}'), f'0/{p}', inv[1] if inv else '', mil(corr), mil(unc),
                     sci(total), sci(ratio), sci(lower), sci(tipico),
                     'OK' if ok else 'ACIMA', e(pos)])
    head = ['Porta', 'Lógica', 'SN', 'CW corrigidos', 'CW não corrigidos', 'CW total (estimado)',
            'CW Error Ratio', 'Pré-FEC BER (lower)', 'Pré-FEC BER (típico)', 'vs limite 10⁻⁵',
            'Pós-FEC BER']
    txt = (f'CW total estimado = CW/s da linha × {fmt_s(win)} das rodadas válidas '
           f'(RS(528,514): 25,78125 Gb/s ÷ 5280 bits = 4,88 M CW/s por lane de 25G; '
           f'QSFP28 100G = 4 lanes). CW Error Ratio = corrigidos / total; pré-FEC BER (lower) = '
           f'ratio / 5280; típico = lower × 5,5. Pós-FEC: com 0 CW não corrigidos, o limite '
           f'superior a 95% é 3 / bits de dados. Referência (100GBASE-CR4, RS(528,514)): '
           f'pré-FEC ≤ 1×10⁻⁵, pós-FEC ≤ 1×10⁻¹².')
    res = ('todos abaixo do limite de pré-FEC e sem CW não corrigido' if not ruins
           else pl(ruins, 'módulo acima do limite ou com CW não corrigido',
                   'módulos acima do limite ou com CW não corrigido'))
    return (f'<h4>BER estimado por módulo</h4><p>{e(txt)}</p>'
            + table(head, rows) + f'<p><strong>{e(res)}.</strong></p>')


def build_storm_chart(seg):
    """Mapa de calor: modulos (portas) com contagem x rodadas do ft_storm_check.

    So entram as portas com alguma contagem nas leituras validas. A celula e a
    soma dos contadores da porta naquela rodada; contador que nao e CW corrigido
    (erro de verdade) ganha borda vermelha e '!'."""
    st = analyze_storm(seg)
    checks = st['valid']
    if not checks:
        return ''
    cel = {}
    for j, c in enumerate(checks):
        for p, n, v in c['corr']:
            d = cel.setdefault((p, j), {'corr': 0, 'err': []})
            d['corr'] += v
        for p, n, v in c['port'] + c['unc'] + c['other']:
            d = cel.setdefault((p, j), {'corr': 0, 'err': []})
            d['err'].append(f'{n}={v}')
    portas = sorted({p for p, _ in cel})
    if not portas:
        return ('<h3>Módulos com contagem por rodada</h3>'
                '<p>Nenhum módulo com contagem nas rodadas válidas.</p>')
    tot = {p: sum(d['corr'] for (q, _), d in cel.items() if q == p) for p in portas}
    nrod = {p: sum(1 for (q, _) in cel if q == p) for p in portas}

    cw, ch, lw, top, rw = 34, 24, 230, 46, 120
    w = lw + cw * len(checks) + rw
    h = top + ch * len(portas) + 64
    s = [f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" '
         f'aria-label="Módulos com contagem por rodada" '
         f'style="font-family:Segoe UI,Arial,sans-serif;font-size:11px">']
    for j, c in enumerate(checks):
        x = lw + j * cw + cw / 2
        s.append(f'<text x="{x}" y="16" text-anchor="middle" fill="#555">R{j + 1}</text>'
                 f'<text x="{x}" y="30" text-anchor="middle" fill="#888" font-size="9">'
                 f'{c["end"].strftime("%H:%M")}</text>')
    s.append(f'<text x="{lw + cw * len(checks) + 8}" y="30" fill="#555">CW corr. · rodadas</text>')
    for i, p in enumerate(portas):
        y = top + i * ch
        front = p + 1 if p < 48 else None    # inventario numera a frente: 1..48
        inv = seg['inv'].get(front) if front else None
        nome = f'{port_label(f"0/{p}")} (0/{p})' + (f' · {inv[1]}' if inv else '')
        s.append(f'<text x="{lw - 8}" y="{y + ch / 2 + 4}" text-anchor="end" fill="#222">{e(nome)}</text>')
        for j, c in enumerate(checks):
            x = lw + j * cw
            d = cel.get((p, j))
            jan = f'{c["start"].strftime("%H:%M:%S")}–{c["end"].strftime("%H:%M:%S")}'
            if not d:
                s.append(f'<rect x="{x + 1}" y="{y + 1}" width="{cw - 2}" height="{ch - 2}" rx="3" '
                         f'fill="#f3f3f3"><title>{e(nome)}, R{j + 1} ({jan}): 0</title></rect>')
                continue
            k = heat_faixa(d['corr']) if d['corr'] else 0
            cor = HEAT_FAIXAS[k][1] if d['corr'] else '#ffffff'
            borda = (f' stroke="{HEAT_FALHA}" stroke-width="2"' if d['err'] else '')
            ber = d['corr'] / (fec_cw_s(p) * (c['end'] - c['start']).total_seconds()) / FEC_CW_BITS
            dica = f'{nome}, R{j + 1} ({jan}): CW corrigidos {d["corr"]}, pré-FEC BER (lower) {sci(ber)}' + \
                   (', ' + ', '.join(d['err']) if d['err'] else '')
            s.append(f'<g><title>{e(dica)}</title><rect x="{x + 1}" y="{y + 1}" width="{cw - 2}" '
                     f'height="{ch - 2}" rx="3" fill="{cor}"{borda}/>')
            txt = ('!' if d['err'] else '') + (abrev(d['corr']) if d['corr'] else '')
            fill = '#fff' if d['corr'] and k >= HEAT_ESCURO else '#222'
            s.append(f'<text x="{x + cw / 2}" y="{y + ch / 2 + 4}" text-anchor="middle" '
                     f'fill="{fill}" font-size="10">{e(txt)}</text></g>')
        s.append(f'<text x="{lw + cw * len(checks) + 8}" y="{y + ch / 2 + 4}" fill="#222">'
                 f'{mil(tot[p])} · {nrod[p]}/{len(checks)}</text>')
    y = top + ch * len(portas) + 22
    x = lw
    s.append(f'<text x="{lw - 8}" y="{y + 12}" text-anchor="end" fill="#555">CW corrigidos na rodada:</text>')
    for lim, cor, rot in HEAT_FAIXAS:
        s.append(f'<rect x="{x}" y="{y}" width="16" height="16" rx="3" fill="{cor}"/>'
                 f'<text x="{x + 20}" y="{y + 12}" fill="#555">{rot}</text>')
        x += 26 + 7 * len(rot)
    s.append(f'<rect x="{x}" y="{y}" width="16" height="16" rx="3" fill="#fff" stroke="{HEAT_FALHA}" '
             f'stroke-width="2"/><text x="{x + 20}" y="{y + 12}" fill="#555">! erro de verdade '
             f'(GET_PORT_ERR / FEC não corrigido)</text>')
    s.append('</svg>')
    nerr = sum(1 for d in cel.values() if d['err'])
    return (f'<h3>Módulos com contagem por rodada (ft_storm_check)</h3>'
            f'<p>{pl(len(portas), "módulo", "módulos")} com contagem em {len(checks)} rodadas válidas; '
            f'{"nenhuma rodada com erro de verdade, só CW corrigido" if not nerr else pl(nerr, "célula com erro de verdade", "células com erro de verdade")}. '
            f'Passe o mouse numa célula para ver a janela e os contadores.</p>'
            f'<div style="overflow-x:auto">{"".join(s)}</div>'
            + build_fec_ber_table(seg, checks, portas))


def abrev(n):
    if n >= 10000:
        return f'{n / 1000:.0f}k'
    if n >= 1000:
        return f'{n / 1000:.1f}k'
    return str(n)


def build_storm_html(seg):
    st = analyze_storm(seg)
    parts = []
    if st['discarded']:
        d = st['discarded'][0]
        parts.append(f'<p>Leitura descartada em {fmt_dt(d["end"])} (zera os contadores; inclui a subida '
                     f'dos links e a montagem da cobra): RESPOSTA {e(d["resp"])}, '
                     f'{pl(len(d["port"]) + len(d["unc"]) + len(d["corr"]) + len(d["other"]), "contador", "contadores")} '
                     f'diferentes de zero.</p>')
    if not st['valid']:
        parts.insert(0, '<p><b>Contadores (ft_storm_check):</b> nenhuma leitura válida — só a que zera os contadores.</p>')
        return '\n'.join(parts), 'Contadores: só a leitura que zera, nenhuma janela válida.', False
    ok = not st['bad']
    res = ('GET_PORT_ERR zerado e uncorrectedFecCodeword = 0 em todas as leituras' if ok
           else pl(len(st['bad']), 'leitura com erro', 'leituras com erro'))
    parts.insert(0,
        f'<p><b>Contadores (eq.marvell:ft_storm_check, GET_PORT_ERR e GET_FEC, leitura que zera)</b></p>'
        f'<p>De {fmt_dt(st["first"])} a {fmt_dt(st["last"])} ({fmt_dur(st["first"], st["last"])}), '
        f'{pl(len(st["valid"]), "leitura válida", "leituras válidas")}, maior intervalo entre leituras '
        f'{int(st["max_win"] // 60)} min {int(st["max_win"] % 60):02d} s: <b>{e(res)}</b>.</p>')
    if st['corr_only']:
        parts.append(f'<p>{pl(len(st["corr_only"]), "leitura", "leituras")} só com correctedFecCodeword '
                     '(o ft_storm_check devolve erro, mas CW corrigido é esperado com RS-FEC; '
                     'não há total de CW nesta saída para calcular o BER).</p>')
    if st['acc']:
        rows = [[e(f'0/{p}'), e(port_label(f'0/{p}')), e(n), e(a['sum']), e(a['n']),
                 e(a['last'].strftime('%d/%m %H:%M'))]
                for (p, n), a in sorted(st['acc'].items())]
        parts.append('<p>Contadores diferentes de zero nas leituras válidas (soma):</p>' +
                     table(['Lógica', 'Porta', 'Contador', 'Soma', 'Leituras', 'Última'], rows))
    txt = (f'Contadores (ft_storm_check) de {fmt_dt(st["first"])} a {fmt_dt(st["last"])}, '
           f'{pl(len(st["valid"]), "leitura", "leituras")}: {res}.')
    if st['corr_only']:
        corr = sorted({p for c in st['corr_only'] for p, _, _ in c['corr']})
        txt += (f' CW corrigidos (RESPOSTA != 55, esperado com RS-FEC) em '
                f'{pl(len(st["corr_only"]), "leitura", "leituras")}, portas '
                + ', '.join(f'0/{p}' for p in corr) + '.')
    return '\n'.join(parts), txt, ok


def build_traffic_html(seg, tr):
    snake = seg['snake'][-1][1] if seg['snake'] else '(config_anatel_marvell não aparece neste log)'
    rsfec = seg['rsfec'][-1][1] if seg['rsfec'] else ''
    nfail = len(tr['fail_reads'])
    ok = nfail == 0 and not tr['short']
    res = 'sem falhas' if ok else pl(nfail, 'leitura com falha', 'leituras com falha')
    taxas = sorted({p for st in tr['ports'].values() for p in st['pct']})
    rows = []
    for p in tr['order']:
        st = tr['ports'][p]
        fail = (f'<b>{st["fail"]}</b> (última {st["fail_ts"][-1].strftime("%d/%m %H:%M")})'
                if st['fail'] else '0')
        rows.append([e(port_label(p)), e(p),
                     e(f'{min(st["tx"]):.3f} – {max(st["tx"]):.3f}'),
                     e(f'{min(st["rx"]):.3f} – {max(st["rx"]):.3f}'),
                     e(f'{min(st["pct"])}%'), e(st['n']), fail])
    head = (f'<p><b>Tráfego</b> ({e(snake)})</p>'
            + (f'<p>{e(rsfec)}</p>' if rsfec else '')
            + f'<p>Início: {fmt_dt(tr["first"])}. Fim: {fmt_dt(tr["last"])}. '
              f'Tempo de teste: {fmt_dur(tr["first"], tr["last"])}. '
              f'{pl(len(tr["reads"]), "leitura", "leituras")} de taxa (mínima {tr["min_rate"]}%), '
              f'{tr["nports"]} portas: <b>{e(res)}</b>. '
              f'Taxa lida pela placa: {", ".join(f"{t}%" for t in taxas)}.</p>')
    extra = ''
    if tr['short']:
        extra += f'<p>{pl(len(tr["short"]), "leitura", "leituras")} com menos de {tr["nports"]} portas.</p>'
    if tr['gaps']:
        extra += ('<p>Intervalos sem leitura de taxa (maiores que %d s): ' % GAP_S +
                  e('; '.join(f'{a.strftime("%d/%m %H:%M:%S")} a {b.strftime("%H:%M:%S")}'
                              for a, b in tr['gaps'])) + '</p>')
    body = table(['Porta', 'Lógica', 'Tx Gb/s (mín – máx)', 'Rx Gb/s (mín – máx)',
                  'Taxa mín', 'Leituras', 'Leituras com falha'], rows)
    txt = (f'Tráfego {snake}. {rsfec + ". " if rsfec else ""}'
           f'{fmt_dt(tr["first"])} a {fmt_dt(tr["last"])} ({fmt_dur(tr["first"], tr["last"])}), '
           f'{pl(len(tr["reads"]), "leitura", "leituras")}, {tr["nports"]} portas: {res}.')
    return head + extra + body, txt, ok


def build_prbs_html(pr):
    nb = len(pr['acc'])
    ok = nb == 0 and not pr['short']
    t0 = pr['start'] or pr['first']
    res = (f'{pr["lanes"]} lanes Passed com 0 erros em todas as leituras' if ok
           else pl(nb, 'lane com falha', 'lanes com falha') + ' em alguma leitura')
    head = (f'<p><b>PRBS31</b></p><p>Início: {fmt_dt(t0)}'
            + ('' if pr['start'] else ' (primeira leitura; o início não aparece no log)')
            + f'. Última leitura: {fmt_dt(pr["last"])}. Tempo de teste: {fmt_dur(t0, pr["last"])}. '
              f'{len(pr["reads"])} leituras: <b>{e(res)}</b>.</p>')
    extra = ''
    if pr['short']:
        extra += f'<p>{pl(len(pr["short"]), "leitura", "leituras")} com menos de {pr["lanes"]} lanes.</p>'
    if pr['acc']:
        rows = [[e(p), e(l), e(a['n']), e('/'.join(sorted(a['status']))), e(hex(a['max_err'])),
                 e(a['last'].strftime('%d/%m %H:%M'))] for (p, l), a in sorted(
                    pr['acc'].items(), key=lambda kv: (int(kv[0][0].split('/')[1]), kv[0][1]))]
        extra += '<p>Lanes com falha:</p>' + table(
            ['Interface', 'Lane', 'Leituras com falha', 'Status', 'Maior Errors', 'Última'], rows)
    last = pr['reads'][-1]
    rows = [[e(x['port']), e(x['lane']), e(x['status']), e(x['lock']), e(x['err_hex']), e(x['ber'])]
            for x in last['rows']]
    body = (f'<p>Última leitura ({fmt_dt(last["ts"])}):</p>' +
            table(['Interface', 'Lane', 'Status', 'Lock', 'Errors', 'BER'], rows))
    txt = f'PRBS31 de {fmt_dt(t0)} a {fmt_dt(pr["last"])} ({fmt_dur(t0, pr["last"])}), {len(pr["reads"])} leituras: {res}.'
    return head + extra + body, txt, ok


CSS = """
body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222;max-width:1200px}
h1{font-size:1.3rem}h2{font-size:1.1rem;margin-top:28px;border-bottom:1px solid #ddd;padding-bottom:4px}
table{border-collapse:collapse;font-size:.85rem;margin:6px 0 14px}
th,td{border:1px solid #ccc;padding:2px 8px;text-align:left}th{background:#f3f3f3}
.ok{color:#2e7d32;font-weight:bold}.fail{color:#c62828;font-weight:bold}
.box{border:1px solid #ddd;border-radius:6px;padding:10px 14px;margin:10px 0;background:#fafafa}
.btn{font-size:.8rem;padding:4px 12px;border:1px solid #bbb;border-radius:4px;background:#fff;cursor:pointer;margin:4px 0}
.btn.copied{background:#e8f5e9;border-color:#2e7d32;color:#2e7d32}
pre{background:#f6f6f6;padding:8px;font-size:.8rem}
"""

JS = """
function copyBlock(btn, id) {
  const el = document.getElementById(id);
  const htmlS = el.innerHTML, textS = el.innerText;
  const flash = () => { const o = btn.textContent; btn.textContent = '✓ Copiado!'; btn.classList.add('copied');
    setTimeout(() => { btn.textContent = o; btn.classList.remove('copied'); }, 1800); };
  try {
    const item = new ClipboardItem({'text/html': new Blob([htmlS], {type: 'text/html'}),
                                    'text/plain': new Blob([textS], {type: 'text/plain'})});
    navigator.clipboard.write([item]).then(flash).catch(() =>
      navigator.clipboard.writeText(textS).then(flash).catch(() => prompt('Copie:', textS)));
  } catch (err) {
    navigator.clipboard.writeText(textS).then(flash).catch(() => prompt('Copie:', textS));
  }
}
"""


def build_report(fp, segs, zip_name, viavi=(), porta=None):
    sections, console, zipar = [], [], []
    nboots = sum(1 for s in segs if s['boot'])
    for i, seg in enumerate(segs):
        tr = analyze_traffic(seg)
        pr = analyze_prbs(seg)
        if not (tr or pr or seg['cnt'] or seg['storm']):
            continue
        sid = f's{i}'
        resumo = seg['resumo']
        dut = next((l for l in resumo if l.startswith('DUT')), 'DUT: (resumo do boot não aparece neste log)')
        parts, txts, oks = [], [], []
        parts.append('<p>' + '<br>'.join(e(l) for l in resumo) + '</p>' if resumo else f'<p>{e(dut)}</p>')
        if seg.get('desde'):
            corte = f'Leituras consideradas a partir de {fmt_dt(seg["desde"])} (--desde); as anteriores ficaram fora.'
            parts.append(f'<p><strong>{e(corte)}</strong></p>')
            txts.append(corte)
        if tr:
            h, t, ok = build_traffic_html(seg, tr)
            parts.append(h); txts.append(t); oks.append(ok)
        if seg['storm']:
            h, t, ok = build_storm_html(seg)
            parts.append(h); txts.append(t); oks.append(ok)
        if seg['cnt'] or (tr and not seg['storm']):
            h, t = build_counters_html(seg, tr)
            parts.append(h); txts.append(t)
        if pr:
            h, t, ok = build_prbs_html(pr)
            parts.append(h); txts.append(t); oks.append(ok)
        if tr:
            h, t, ok, arqs = build_viavi_html(viavi_do_segmento(viavi, seg, tr, porta), porta)
            parts.append(h); txts.append(t)
            if ok is not None:
                oks.append(ok)
            zipar += arqs
        parts.append(f'<p>Log: {e(zip_name)}</p>')
        boot = f'boot em {fmt_dt(seg["boot"])}' if seg['boot'] else 'log começa com a placa já ligada'
        status = 'ok' if oks and all(oks) else 'fail'
        sections.append(
            f'<h2>{e(dut)} — {e(boot)} — <span class="{status}">'
            f'{"sem falhas" if status == "ok" else "ver falhas"}</span></h2>'
            f'<button class="btn" onclick="copyBlock(this,\'{sid}\')">📋 Copiar para o Yodiz</button>'
            f'<div class="box" id="{sid}">' + '\n'.join(parts) + '</div>'
            + (build_storm_chart(seg) if seg['storm'] else ''))
        console.append(f'[{boot}] {dut}')
        console += ['   ' + t for t in txts]

    aviso = ''
    if nboots > 1:
        aviso = (f'<p class="fail">A placa reiniciou {nboots} vezes neste log: '
                 + e(', '.join(fmt_dt(s['boot']) for s in segs if s['boot']))
                 + '. Cada boot está numa seção separada.</p>')
    if not sections:
        sections.append('<p>Nenhuma leitura de tráfego, PRBS ou contadores neste log.</p>')
    page = (f'<!DOCTYPE html><html lang="pt-br"><head><meta charset="utf-8">'
            f'<title>Tráfego {e(fp.name)}</title><style>{CSS}</style></head><body>'
            f'<h1>Relatório de tráfego / PRBS — {e(fp.name)}</h1>'
            f'<p>Gerado em {datetime.now().strftime("%d/%m/%Y %H:%M")} por trafego_report.py.</p>'
            + aviso + '\n'.join(sections) + f'<script>{JS}</script></body></html>')
    return page, console, zipar


def ascii_pt(s):
    """Sem acentos, para o console do cmd."""
    return unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()


# ── Entrada ────────────────────────────────────────────────────────────────────

def resolve_log_path(arg):
    p = Path(arg)
    for c in (TERATERM_DIR / p.name, p):     # o teraterm5 e a fonte: sempre atualiza a copia
        if c.exists():
            return c
    return p


def main():
    args = sys.argv[1:]
    abrir = '--sem-abrir' not in args
    args = [a for a in args if a != '--sem-abrir']
    opc = {}
    for o in ('--porta', '--viavi', '--desde'):
        if o in args:
            i = args.index(o)
            if i + 1 >= len(args):
                print(f'{o} precisa de um valor')
                sys.exit(1)
            opc[o] = args[i + 1]
            del args[i:i + 2]
    porta = int(opc['--porta']) if '--porta' in opc else None
    if not args:
        print('Uso: trafego_report.py <arquivo.log> [--porta N] [--viavi DIR] [--desde "AAAA-MM-DD HH:MM:SS"] [--sem-abrir]')
        print('     --desde: ignora as leituras de antes desse horario (aceita so HH:MM:SS)')
        print(f'     (busca primeiro em {TERATERM_DIR})')
        sys.exit(1)
    fp = resolve_log_path(args[0])
    if not fp.exists():
        print(f'Arquivo nao encontrado: {fp}')
        sys.exit(1)
    local = Path.cwd() / fp.name
    if fp.resolve() != local.resolve():
        shutil.copy2(fp, local)
        print(f'Log copiado para: {local}')
        fp = local

    segs = parse(fp)
    if '--desde' in opc:
        try:
            desde = parse_desde(opc['--desde'], segs)
        except ValueError as ex:
            print(ex)
            sys.exit(1)
        apply_desde(segs, desde)
        print(f'Leituras a partir de {fmt_dt(desde)}')
    zip_path = fp.with_suffix('.zip')
    pasta_viavi = Path(opc['--viavi']) if '--viavi' in opc else fp.parent / 'report'
    viavi, avisos = viavi_carrega(pasta_viavi)
    page, console, zipar = build_report(fp, segs, zip_path.name, viavi, porta)
    out = fp.with_name(fp.stem + '_report.html')
    out.write_text(page, encoding='utf-8')
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.write(fp, fp.name)
        z.write(out, out.name)
        for a in zipar:
            z.write(a, 'viavi/' + a.name)

    for l in avisos:
        print(ascii_pt(l))
    for l in console:
        print(ascii_pt(l))
    print(f'\nRelatorio: {out}')
    print(f'Zip:       {zip_path}')
    if abrir:
        os.startfile(out)


if __name__ == '__main__':
    main()
