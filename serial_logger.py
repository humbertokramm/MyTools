#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
serial_logger.py - servidor de console serial que nunca perde o log.

Roda na máquina que tem as portas seriais (ex.: PC da câmara 172.22.239.100).
Para cada porta configurada:

  * mantém a serial aberta o tempo todo e grava tudo num log com timestamp,
    haja ou não alguém conectado;
  * se o adaptador USB cair, tenta reabrir sozinho a cada poucos segundos;
  * abre uma porta TCP (telnet) para o Tera Term; aceita vários clientes ao
    mesmo tempo, todos veem a saída e todos podem digitar;
  * ao conectar, reenvia as últimas linhas recebidas (--replay) para você
    ver o que aconteceu enquanto estava desconectado;
  * registra no log quem conectou/desconectou e, opcionalmente, o que foi
    digitado (linhas marcadas com ">>").

Convive com o ser2net: usa o mesmo lock UUCP (/var/lock/LCK..<device>), então
enquanto o serial_logger estiver com a porta o ser2net recusa abri-la, e
vice-versa (o logger espera o lock ser liberado).

Compatível com Python 3.6 (Ubuntu 18.04) e pyserial 3.4.

Uso:
  serial_logger.py -c serial_logger.json
  serial_logger.py --port equip3:/dev/equipamento3:115200:5003

Formato do --port:  nome:dispositivo:baud:porta_tcp
  O dispositivo aceita URLs do pyserial (ex.: loop:// para teste).

Arquivo JSON (as chaves de "defaults" valem para todas as portas):
  {
    "logdir": "/home/datacom/serial_logs",
    "defaults": {"replay": 200, "log_tx": true, "bind": "0.0.0.0"},
    "ports": [
      {"name": "equip3", "device": "/dev/equipamento3", "baud": 115200, "tcp": 5003}
    ]
  }

Logs: <logdir>/<nome>/<nome>_AAAAMMDD.log  (um arquivo por dia)
"""

import argparse
import collections
import datetime
import errno
import json
import os
import signal
import socket
import sys
import threading
import time

import serial

VERSAO = "1.0"

# --------------------------------------------------------------------------
# Telnet
# --------------------------------------------------------------------------
IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
OPT_ECHO, OPT_SGA, OPT_BINARY = 1, 3, 0

# O servidor ecoa (na verdade, quem ecoa é o equipamento) e suprime go-ahead:
# faz o Tera Term trabalhar caractere a caractere, como no ser2net.
TELNET_NEGOCIACAO = bytes([IAC, WILL, OPT_ECHO, IAC, WILL, OPT_SGA,
                           IAC, DO, OPT_SGA])


class FiltroTelnet(object):
    """Remove comandos telnet do que o cliente manda; devolve só os dados."""

    def __init__(self):
        self.estado = 0          # 0 normal, 1 após IAC, 2 opção, 3 SB, 4 SB+IAC
        self.ultimo_cr = False

    def processa(self, dados):
        saida = bytearray()
        for b in bytearray(dados):
            if self.estado == 0:
                if b == IAC:
                    self.estado = 1
                    continue
                # NVT: CR NUL -> CR
                if self.ultimo_cr and b == 0:
                    self.ultimo_cr = False
                    continue
                self.ultimo_cr = (b == 13)
                saida.append(b)
            elif self.estado == 1:
                if b == IAC:
                    saida.append(IAC)
                    self.estado = 0
                elif b in (WILL, WONT, DO, DONT):
                    self.estado = 2
                elif b == SB:
                    self.estado = 3
                else:
                    self.estado = 0
            elif self.estado == 2:
                self.estado = 0
            elif self.estado == 3:
                if b == IAC:
                    self.estado = 4
            elif self.estado == 4:
                self.estado = 0 if b == SE else 3
        return bytes(saida)


def escapa_telnet(dados):
    return dados.replace(b"\xff", b"\xff\xff")


# --------------------------------------------------------------------------
# Lock UUCP (mesmo formato do ser2net)
# --------------------------------------------------------------------------
LOCK_DIR = "/var/lock"


def _caminho_lock(device):
    if "://" in device or os.name != "posix":
        return None
    return os.path.join(LOCK_DIR, "LCK.." + os.path.basename(device))


def _pid_vivo(pid):
    try:
        os.kill(pid, 0)
    except OSError as e:
        return e.errno == errno.EPERM
    return True


def pega_lock(device):
    """True se conseguiu o lock (ou se lock não se aplica). False se ocupado."""
    caminho = _caminho_lock(device)
    if not caminho or not os.path.isdir(LOCK_DIR):
        return True
    for _ in range(2):
        try:
            fd = os.open(caminho, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except OSError as e:
            if e.errno != errno.EEXIST:
                return True     # sem permissão em /var/lock: segue sem lock
            try:
                with open(caminho) as f:
                    pid = int(f.read().strip() or "0")
            except (OSError, ValueError):
                pid = 0
            if pid == os.getpid():
                return True
            if pid and _pid_vivo(pid):
                return False
            try:
                os.unlink(caminho)  # lock velho
            except OSError:
                return False
            continue
        os.write(fd, ("%10d\n" % os.getpid()).encode())
        os.close(fd)
        return True
    return False


def solta_lock(device):
    caminho = _caminho_lock(device)
    if not caminho:
        return
    try:
        with open(caminho) as f:
            if int(f.read().strip() or "0") != os.getpid():
                return
        os.unlink(caminho)
    except (OSError, ValueError):
        pass


# --------------------------------------------------------------------------
# Log com timestamp por linha, arquivo diário
# --------------------------------------------------------------------------
def agora_txt():
    t = datetime.datetime.now()
    return t.strftime("%Y-%m-%d %H:%M:%S.") + "%03d" % (t.microsecond // 1000)


class LogDiario(object):
    """Grava linhas com timestamp; troca de arquivo à meia-noite."""

    PARCIAL_TIMEOUT = 0.5   # linha sem \n é gravada depois desse tempo parada

    def __init__(self, logdir, nome):
        self.dir = os.path.join(logdir, nome)
        self.nome = nome
        self.dia = None
        self.arq = None
        self.lock = threading.Lock()
        self.pendente = b""
        self.t_pendente = 0.0
        self.historico = collections.deque(maxlen=2000)
        if not os.path.isdir(self.dir):
            os.makedirs(self.dir)

    def _arquivo(self):
        dia = datetime.date.today().strftime("%Y%m%d")
        if dia != self.dia:
            if self.arq:
                self.arq.close()
            caminho = os.path.join(self.dir, "%s_%s.log" % (self.nome, dia))
            self.arq = open(caminho, "a", encoding="utf-8", errors="replace")
            self.dia = dia
        return self.arq

    def _grava(self, marca, texto):
        linha = "%s %s %s" % (agora_txt(), marca, texto)
        f = self._arquivo()
        f.write(linha + "\n")
        f.flush()
        if marca == "|":
            self.historico.append(texto)

    @staticmethod
    def _limpa(b):
        txt = b.decode("utf-8", errors="replace")
        txt = txt.replace("\r", "")
        # tira caracteres de controle exceto TAB e ESC (sequências de cor ficam)
        return "".join(c for c in txt if c >= " " or c in "\t\x1b")

    def rx(self, dados):
        """Bytes vindos da serial."""
        with self.lock:
            buf = self.pendente + dados
            partes = buf.split(b"\n")
            self.pendente = partes.pop()
            for p in partes:
                self._grava("|", self._limpa(p))
            if self.pendente:
                self.t_pendente = time.time()

    def flush_parcial(self, forcar=False):
        with self.lock:
            if self.pendente and (forcar or time.time() - self.t_pendente
                                  >= self.PARCIAL_TIMEOUT):
                self._grava("|", self._limpa(self.pendente))
                self.pendente = b""

    def evento(self, texto):
        with self.lock:
            if self.pendente:
                self._grava("|", self._limpa(self.pendente))
                self.pendente = b""
            self._grava("#", texto)

    def tx(self, texto):
        with self.lock:
            self._grava(">>", texto)

    def ultimas(self, n):
        with self.lock:
            hist = list(self.historico)
        return hist[-n:] if n > 0 else []

    def fecha(self):
        with self.lock:
            if self.arq:
                self.arq.close()
                self.arq = None


# --------------------------------------------------------------------------
# Porta: serial + servidor TCP
# --------------------------------------------------------------------------
class Cliente(object):
    def __init__(self, sock, endereco):
        self.sock = sock
        self.endereco = "%s:%d" % endereco[:2]
        self.filtro = FiltroTelnet()
        self.linha_tx = bytearray()
        self.lock_envio = threading.Lock()
        self.vivo = True

    def envia(self, dados):
        if not self.vivo:
            return
        try:
            with self.lock_envio:
                self.sock.sendall(dados)
        except (OSError, socket.timeout):
            self.vivo = False


class Porta(object):
    REABRE_INTERVALO = 3.0

    def __init__(self, cfg, logdir, parar):
        self.nome = cfg["name"]
        self.device = cfg["device"]
        self.baud = int(cfg.get("baud", 115200))
        self.tcp = int(cfg["tcp"])
        self.bind = cfg.get("bind", "0.0.0.0")
        self.replay = int(cfg.get("replay", 200))
        self.log_tx = bool(cfg.get("log_tx", True))
        self.parar = parar
        self.log = LogDiario(logdir, self.nome)
        self.ser = None
        self.lock_ser = threading.Lock()
        self.clientes = []
        self.lock_cli = threading.Lock()

    # ---------------- serial ----------------
    def _abre_serial(self):
        if not pega_lock(self.device):
            return "em uso por outro processo (lock UUCP)"
        try:
            s = serial.serial_for_url(self.device, do_not_open=True)
            s.baudrate = self.baud
            s.timeout = 0.2
            s.open()
        except (serial.SerialException, OSError, ValueError) as e:
            solta_lock(self.device)
            return str(e)
        with self.lock_ser:
            self.ser = s
        return None

    def _fecha_serial(self):
        with self.lock_ser:
            s, self.ser = self.ser, None
        if s:
            try:
                s.close()
            except Exception:
                pass
        solta_lock(self.device)

    def loop_serial(self):
        ultimo_erro = None
        while not self.parar.is_set():
            if self.ser is None:
                erro = self._abre_serial()
                if erro:
                    if erro != ultimo_erro:
                        self.log.evento("serial %s indisponível: %s"
                                        % (self.device, erro))
                        self._avisa_clientes("\r\n[serial_logger] %s "
                                             "indisponivel: %s\r\n"
                                             % (self.device, erro))
                        ultimo_erro = erro
                    self.parar.wait(self.REABRE_INTERVALO)
                    continue
                ultimo_erro = None
                self.log.evento("serial %s aberta (%d baud)"
                                % (self.device, self.baud))
                self._avisa_clientes("\r\n[serial_logger] serial aberta\r\n")
            try:
                dados = self.ser.read(4096)
            except (serial.SerialException, OSError) as e:
                self.log.evento("serial %s caiu: %s" % (self.device, e))
                self._avisa_clientes("\r\n[serial_logger] serial caiu: %s\r\n"
                                     % e)
                self._fecha_serial()
                continue
            if dados:
                self.log.rx(dados)
                self._difunde(escapa_telnet(dados))
            else:
                self.log.flush_parcial()
        self.log.flush_parcial(forcar=True)
        self._fecha_serial()

    def escreve_serial(self, dados):
        with self.lock_ser:
            s = self.ser
            if s is None:
                return False
            try:
                s.write(dados)
            except (serial.SerialException, OSError):
                return False
        return True

    # ---------------- clientes ----------------
    def _difunde(self, dados):
        with self.lock_cli:
            clientes = list(self.clientes)
        for c in clientes:
            c.envia(dados)

    def _avisa_clientes(self, texto):
        self._difunde(texto.encode("utf-8"))

    def loop_tcp(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.bind, self.tcp))
        srv.listen(5)
        srv.settimeout(1.0)
        while not self.parar.is_set():
            try:
                sock, end = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.parar.is_set():
                    break
                raise
            t = threading.Thread(target=self._atende, args=(sock, end),
                                 name="%s-cli" % self.nome)
            t.daemon = True
            t.start()
        srv.close()

    def _configura_socket(self, sock):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # keepalive agressivo: detecta conexão morta em ~1 min (Linux)
        for opt, val in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10),
                         ("TCP_KEEPCNT", 3)):
            if hasattr(socket, opt):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def _atende(self, sock, end):
        self._configura_socket(sock)
        cli = Cliente(sock, end)
        with self.lock_cli:
            outros = len(self.clientes)
        banner = ("\r\n%s porta %s (%s %d baud) - serial_logger %s\r\n"
                  "log: %s\r\n" % (socket.gethostname(), self.nome,
                                   self.device, self.baud, VERSAO,
                                   self.log.dir))
        if outros:
            banner += "%d outro(s) cliente(s) conectado(s)\r\n" % outros
        if self.ser is None:
            banner += "ATENCAO: serial indisponivel no momento\r\n"
        cli.envia(TELNET_NEGOCIACAO)
        cli.envia(banner.encode("utf-8"))
        ultimas = self.log.ultimas(self.replay)
        if ultimas:
            cli.envia(("---- ultimas %d linhas ----\r\n" % len(ultimas))
                      .encode("utf-8"))
            cli.envia(escapa_telnet("\r\n".join(ultimas).encode("utf-8")))
            cli.envia(b"\r\n---- ao vivo ----\r\n")
        with self.lock_cli:
            self.clientes.append(cli)
        self.log.evento("cliente %s conectou" % cli.endereco)
        try:
            while cli.vivo and not self.parar.is_set():
                sock.settimeout(1.0)
                try:
                    dados = sock.recv(4096)
                except socket.timeout:
                    continue
                if not dados:
                    break
                dados = cli.filtro.processa(dados)
                if not dados:
                    continue
                if not self.escreve_serial(dados):
                    cli.envia(b"\r\n[serial_logger] serial indisponivel, "
                              b"nada enviado\r\n")
                if self.log_tx:
                    self._registra_tx(cli, dados)
        except OSError:
            pass
        finally:
            cli.vivo = False
            with self.lock_cli:
                if cli in self.clientes:
                    self.clientes.remove(cli)
            if cli.linha_tx:
                self.log.tx("[%s] %s" % (cli.endereco,
                                         LogDiario._limpa(bytes(cli.linha_tx))))
            self.log.evento("cliente %s desconectou" % cli.endereco)
            try:
                sock.close()
            except OSError:
                pass

    def _registra_tx(self, cli, dados):
        """Acumula o que o cliente digitou e grava linha a linha."""
        for b in bytearray(dados):
            if b in (13, 10):
                if cli.linha_tx:
                    self.log.tx("[%s] %s" % (cli.endereco,
                                             LogDiario._limpa(
                                                 bytes(cli.linha_tx))))
                    cli.linha_tx = bytearray()
            elif b in (8, 127):
                if cli.linha_tx:
                    cli.linha_tx.pop()
            elif b == 3:
                self.log.tx("[%s] ^C" % cli.endereco)
                cli.linha_tx = bytearray()
            else:
                cli.linha_tx.append(b)

    def inicia(self):
        threads = []
        for alvo, sufixo in ((self.loop_serial, "ser"), (self.loop_tcp, "tcp")):
            t = threading.Thread(target=alvo, name="%s-%s" % (self.nome, sufixo))
            t.daemon = True
            t.start()
            threads.append(t)
        return threads


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def parse_port(texto):
    partes = texto.split(":")
    # o dispositivo pode ser URL com ':' (ex.: loop://)
    if len(partes) < 4:
        raise argparse.ArgumentTypeError("use nome:dispositivo:baud:porta_tcp")
    nome, tcp, baud = partes[0], partes[-1], partes[-2]
    device = ":".join(partes[1:-2])
    return {"name": nome, "device": device, "baud": int(baud), "tcp": int(tcp)}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("-c", "--config", help="arquivo JSON de configuração")
    ap.add_argument("--port", action="append", type=parse_port, default=[],
                    help="nome:dispositivo:baud:porta_tcp (pode repetir)")
    ap.add_argument("--logdir", help="pasta dos logs (padrão ~/serial_logs)")
    ap.add_argument("--replay", type=int,
                    help="linhas reenviadas ao conectar (padrão 200)")
    ap.add_argument("--no-log-tx", action="store_true",
                    help="não registrar no log o que os clientes digitam")
    args = ap.parse_args()

    cfg = {"logdir": None, "defaults": {}, "ports": []}
    if args.config:
        with open(args.config, encoding="utf-8") as f:
            cfg.update(json.load(f))
    defaults = dict(cfg.get("defaults") or {})
    if args.replay is not None:
        defaults["replay"] = args.replay
    if args.no_log_tx:
        defaults["log_tx"] = False
    portas_cfg = list(cfg.get("ports") or []) + args.port
    if not portas_cfg:
        ap.error("nenhuma porta configurada (use -c ou --port)")
    logdir = os.path.expanduser(args.logdir or cfg.get("logdir")
                                or "~/serial_logs")

    parar = threading.Event()

    def sinal(_signum, _frame):
        parar.set()
    signal.signal(signal.SIGINT, sinal)
    signal.signal(signal.SIGTERM, sinal)

    portas = []
    for pc in portas_cfg:
        c = dict(defaults)
        c.update(pc)
        p = Porta(c, logdir, parar)
        portas.append(p)
        p.inicia()
        print("%s: %s @ %d baud -> tcp %d, log em %s"
              % (p.nome, p.device, p.baud, p.tcp, p.log.dir), flush=True)

    while not parar.is_set():
        parar.wait(1.0)
    print("encerrando...", flush=True)
    time.sleep(1.5)  # deixa as threads fecharem serial/locks
    for p in portas:
        p.log.evento("serial_logger encerrado")
        p.log.fecha()


if __name__ == "__main__":
    main()
