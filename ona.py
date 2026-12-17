"""Controle do ONA-800 (Viavi) via SCPI sobre SSH: os mesmos verbos do mts.py.

Caminho ate o modulo (diferente do MTS 5800, que usa 8000 -> modulo -> RC):
    5025 (base)   *REM, :PRTM:LIST?  -> "TM400G-1: 8002"
    8002 (modulo) e direto o remote control (rcd) do modulo de transporte
CUIDADO: na porta do modulo, NUNCA mande "*REM" puro. Ele poe o RC em modo GUI OFF e
fecha todas as aplicacoes abertas na tela (17/12/2026: matou dois TermEth25GL2Traffic
em andamento; transportUi.log: "Remote Control removing all test views"). So
"*REM VISIBLE FULL", que mantem a tela. No MTS o *REM puro ia so para a 8000 e para
a porta do modulo, que la nao sao o RC.
A 5025 abre direto da rede, mas a porta do modulo so pelo tunel SSH, entao tudo
passa pelo SSH. Usuario "advisor" (o login avisa que sera removido no release 26.2);
a senha e a remota de System > Remote e vem do Windows Credential Manager,
servico "ONA-800" (na 1a vez pede e salva).

Uso (um ou varios comandos em sequencia, como no mts.py):
    ona.py status
    ona.py traffic-off restart traffic-on
    ona.py traffic-off wait:3 results
    ona.py ":SCPI ..."

Verbos: traffic-on traffic-off start stop restart results status apps
Opcoes: --host 172.22.239.60 (desde 12/2026; o MTS 5800 usava o mesmo IP)
        --user advisor  --service ONA-800  --app <id>  --settle  --delay  --watchdog
"""
import re
import sys

import mts

DEFAULT_HOST = "172.22.239.60"
DEFAULT_USER = "advisor"
DEFAULT_SERVICE = "ONA-800"
PORTA_BASE = 5025
MODULO = "TM400G"          # nome do modulo de transporte no :PRTM:LIST?


def porta_modulo(cli):
    """Pergunta a base (5025) em que porta esta o modulo de transporte."""
    io = mts.canal(cli, PORTA_BASE)
    try:
        io.cmd("*REM", query=True)   # a base responde o *REM com uma linha vazia
        lista = io.cmd(":PRTM:LIST?")
        m = re.search(MODULO + r"[^:,]*:\s*(\d+)", lista or "")
        if m:
            return int(m.group(1))
    finally:
        io.close()
    sys.exit(f"ERRO: modulo {MODULO} nao aparece no :PRTM:LIST? da base ({lista!r}).")


def abrir_rc(cli):
    """Base 5025 -> porta do modulo, que ja e o remote control."""
    p = porta_modulo(cli)
    io = mts.canal(cli, p, timeout=90)
    io.cmd("*REM VISIBLE FULL")      # mantem a GUI/VNC vivos
    print(f"[rc] modulo {MODULO} na porta {p}: {io.cmd('*IDN?')}")
    return io


def main():
    mts.DEFAULT_HOST = DEFAULT_HOST
    mts.DEFAULT_USER = DEFAULT_USER
    mts.DEFAULT_SERVICE = DEFAULT_SERVICE
    mts.abrir_rc = abrir_rc
    mts.main()


if __name__ == "__main__":
    main()
