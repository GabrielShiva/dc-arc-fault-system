from machine import Pin
from time import sleep_us, sleep_ms, ticks_us, ticks_add, ticks_diff
import gc
import json
import math
import select
import sys

ARQUIVO_CONFIG = "config.json"
# Posicao salva a cada movimento (arquivo separado para nao regravar a
# configuracao toda hora). Depois de um reinicio ela volta "nao confirmada".
ARQUIVO_POSICAO = "posicao.json"

# Byte que interrompe um movimento em andamento (enviado sozinho, sem Enter).
# Ctrl-C tambem para, mas encerra o programa.
CARACTERE_PARADA = "!"
# Durante o movimento a serial e verificada mais ou menos a cada tantos ms.
INTERVALO_VERIFICACAO_MS = 20

# ==========================================
# CONFIGURACOES DO SISTEMA
# ==========================================

# Pinos ESP32-C3 -> A4988
PIN_ENABLE = 5
PIN_MS1 = 4
PIN_MS2 = 3
PIN_MS3 = 2
PIN_STEP = 1
PIN_DIR = 0

# Motor de passo
ANGULO_PASSO = 1.8
MICROPASSO = 16        # valor inicial: 1, 2, 4, 8, 16

# Fuso
AVANCO_FUSO = 2.0      # mm por revolucao

# Velocidade linear inicial
VELOCIDADE = 2.0       # mm/s
VELOCIDADE_MAX = 50.0  # limite de seguranca (mm/s)

# Rampa de aceleracao/desaceleracao (perfil trapezoidal)
ACELERACAO = 20.0      # mm/s2 (0 = sem rampa: parte e para na velocidade cheia)
ACELERACAO_MIN = 0.5   # mm/s2 (abaixo disso a rampa fica longa demais)
ACELERACAO_MAX = 5000.0
SEGMENTOS_RAMPA = 200  # a rampa e dividida em ate tantos degraus de velocidade

# Sentido de movimento
SENTIDO_PADRAO = 1     # 1 ou 0

# Tempo de pulso STEP (microssegundos)
PULSO_STEP_US = 5

HABILITADO_INICIAL = True

# Limites de curso por software (mm, em relacao ao zero). None = desligados.
# Movimentos cujo destino caia fora da faixa sao recusados.
LIMITE_MIN = None
LIMITE_MAX = None

# Tabela divisor -> (MS1, MS2, MS3) do A4988
TABELA_MS = {
    1:  (0, 0, 0),
    2:  (1, 0, 0),
    4:  (0, 1, 0),
    8:  (1, 1, 0),
    16: (1, 1, 1),
}

# Tabela inversa: (MS1, MS2, MS3) -> divisor
TABELA_MS_INV = {v: k for k, v in TABELA_MS.items()}
TABELA_MS_INV[(0, 0, 1)] = 16
TABELA_MS_INV[(0, 1, 1)] = 16
TABELA_MS_INV[(1, 0, 1)] = 16


def salvar_config():
    """Salva configuracoes em arquivo JSON."""
    cfg = {
        "micropasso": MICROPASSO,
        "velocidade": VELOCIDADE,
        "aceleracao": ACELERACAO,
        "limites": [LIMITE_MIN, LIMITE_MAX] if limites_ativos() else None,
        "sentido": SENTIDO_PADRAO,
        "habilitado": habilitado,
    }
    try:
        with open(ARQUIVO_CONFIG, "w") as f:
            json.dump(cfg, f)
    except Exception as e:
        print("AVISO: erro ao salvar a configuracao: %s" % e)


def carregar_config():
    """Carrega configuracoes de arquivo JSON."""
    global MICROPASSO, VELOCIDADE, ACELERACAO, SENTIDO_PADRAO, HABILITADO_INICIAL
    global LIMITE_MIN, LIMITE_MAX
    try:
        with open(ARQUIVO_CONFIG, "r") as f:
            cfg = json.load(f)

        m = cfg.get("micropasso", MICROPASSO)
        if m in TABELA_MS:
            MICROPASSO = m

        v = cfg.get("velocidade", VELOCIDADE)
        if isinstance(v, (int, float)) and 0 < v <= VELOCIDADE_MAX:
            VELOCIDADE = float(v)

        a = cfg.get("aceleracao", ACELERACAO)
        if isinstance(a, (int, float)) and (a == 0 or ACELERACAO_MIN <= a <= ACELERACAO_MAX):
            ACELERACAO = float(a)

        lim = cfg.get("limites")
        if (isinstance(lim, list) and len(lim) == 2
                and all(isinstance(x, (int, float)) for x in lim) and lim[0] < lim[1]):
            LIMITE_MIN, LIMITE_MAX = float(lim[0]), float(lim[1])

        s = cfg.get("sentido", SENTIDO_PADRAO)
        if s in (0, 1):
            SENTIDO_PADRAO = s

        h = cfg.get("habilitado", HABILITADO_INICIAL)
        if isinstance(h, bool):
            HABILITADO_INICIAL = h

        print("Configuracao carregada da flash.")
    except OSError:
        print("Arquivo de configuracao nao encontrado. Usando valores padrao.")
    except Exception as e:
        print("Erro ao carregar configuracao:", e)


# ==========================================
# INICIALIZACAO DO HARDWARE
# ==========================================

step = Pin(PIN_STEP, Pin.OUT, value=0)
direcao = Pin(PIN_DIR, Pin.OUT, value=SENTIDO_PADRAO)
enable = Pin(PIN_ENABLE, Pin.OUT, value=1)  # desabilitado ate configurar
ms1 = Pin(PIN_MS1, Pin.OUT)
ms2 = Pin(PIN_MS2, Pin.OUT)
ms3 = Pin(PIN_MS3, Pin.OUT)

# Estado
habilitado = False
micropassos_mm = 0.0
intervalo_step_us = 0
posicao_mm = 0.0       # <--- NOVO: rastreia a posicao atual em mm
# Confianca na posicao:
#   "C" confirmada (ZERO ou CONF depois de ligar)
#   "S" salva: carregada da flash, falta confirmar (o eixo pode ter sido
#       mexido com o ESP desligado)
#   "I" incerta: nao havia posicao salva, ou o ESP desligou no meio de um
#       movimento (a posicao real esta entre a salva e o destino)
# Com limites ligados, so se move com a posicao confirmada.
estado_posicao = "I"
destino_incerto = None # destino do movimento que foi cortado (estado "I")
interrompido = False   # o ultimo movimento foi parado com CARACTERE_PARADA

# Leitura da serial sem bloquear, usada durante o movimento
_entrada = select.poll()
_entrada.register(sys.stdin, select.POLLIN)


# ==========================================
# FUNCOES DE CONFIGURACAO
# ==========================================

def recalcular():
    """Recalcula parametros que dependem de micropasso e velocidade."""
    global micropassos_mm, intervalo_step_us

    passos_rev = 360 / ANGULO_PASSO
    micropassos_rev = passos_rev * MICROPASSO
    micropassos_mm = micropassos_rev / AVANCO_FUSO

    frequencia = VELOCIDADE * micropassos_mm
    intervalo_step_us = int(1_000_000 / frequencia)


def aplicar_micropasso(divisor, pinos=None):
    """Aplica o micropasso nos pinos MS. 'pinos' permite forcar (ms1, ms2, ms3)."""
    global MICROPASSO

    if pinos is None:
        pinos = TABELA_MS[divisor]

    ms1.value(pinos[0])
    ms2.value(pinos[1])
    ms3.value(pinos[2])
    MICROPASSO = divisor
    sleep_ms(1)
    recalcular()


def habilitar(estado):
    global habilitado
    enable.value(0 if estado else 1)  # ENABLE ativo em LOW
    habilitado = estado


def validar_velocidade(v):
    """Verifica se a velocidade e viavel para o micropasso atual."""
    if v <= 0 or v > VELOCIDADE_MAX:
        return False
    freq = v * micropassos_mm
    intervalo = 1_000_000 / freq
    return intervalo >= 2 * PULSO_STEP_US + 20


def limites_ativos():
    return LIMITE_MIN is not None and LIMITE_MAX is not None


def destino_permitido(alvo_mm):
    """Confere o destino contra os limites. Devolve True se pode mover.
    Se a posicao atual ja esta fora da faixa (por exemplo depois de ZERO ou
    de mudar os limites), so aceita movimentos que voltem em direcao a ela
    sem passar do outro lado."""
    if not limites_ativos():
        return True
    if LIMITE_MIN <= alvo_mm <= LIMITE_MAX:
        return True
    # destino fora da faixa: so se ja estiver fora e o movimento aproximar
    p = posicao_mm
    if p < alvo_mm < LIMITE_MIN or LIMITE_MAX < alvo_mm < p:
        print("AVISO: posicao fora dos limites; o movimento aproxima da faixa.")
        return True
    print("ERRO: destino %.4f mm fora dos limites (%.4f a %.4f mm). Movimento recusado."
          % (alvo_mm, LIMITE_MIN, LIMITE_MAX))
    return False


def zerar_posicao():
    """Define a posicao atual como origem (0.0 mm) e a confirma."""
    global posicao_mm, estado_posicao
    posicao_mm = 0.0
    estado_posicao = "C"
    salvar_posicao()


def salvar_posicao(destino=None):
    """Grava a posicao na flash. 'destino' != None marca que um movimento
    vai comecar: se o ESP desligar antes do fim, no proximo inicio a
    posicao fica incerta."""
    d = {"posicao": posicao_mm, "movendo": destino is not None}
    if destino is not None:
        d["destino"] = destino
    try:
        with open(ARQUIVO_POSICAO, "w") as f:
            json.dump(d, f)
    except Exception as e:
        print("AVISO: erro ao salvar a posicao: %s" % e)


def carregar_posicao():
    global posicao_mm, estado_posicao, destino_incerto
    try:
        with open(ARQUIVO_POSICAO, "r") as f:
            d = json.load(f)
        p = d.get("posicao")
        if not isinstance(p, (int, float)) or not abs(p) < 1e6:
            raise ValueError("posicao invalida")
        posicao_mm = float(p)
        if d.get("movendo"):
            estado_posicao = "I"
            dst = d.get("destino")
            if isinstance(dst, (int, float)) and abs(dst) < 1e6:
                destino_incerto = float(dst)
        else:
            estado_posicao = "S"
    except OSError:
        posicao_mm, estado_posicao = 0.0, "I"
    except Exception as e:
        print("Erro ao carregar a posicao:", e)
        posicao_mm, estado_posicao = 0.0, "I"


def descrever_posicao():
    """Texto sobre a confianca na posicao (para STATUS e para o inicio)."""
    if estado_posicao == "C":
        return "Posicao: confirmada"
    if estado_posicao == "S":
        return ("AVISO: posicao NAO confirmada (carregada da flash: %.4f mm). "
                "Use CONF se o eixo nao foi mexido, ou ZERO no ponto de referencia."
                % posicao_mm)
    if destino_incerto is not None:
        return ("AVISO: posicao INCERTA: o ESP desligou durante um movimento de %.4f "
                "para %.4f mm. Use ZERO no ponto de referencia (ou CONF para aceitar "
                "%.4f mm)." % (posicao_mm, destino_incerto, posicao_mm))
    return ("AVISO: posicao INCERTA: nao ha posicao salva. Use ZERO no ponto de "
            "referencia (ou CONF para aceitar %.4f mm)." % posicao_mm)


# ==========================================
# MOVIMENTO
# ==========================================

def parada_pedida():
    """Le o que chegou pela serial durante o movimento. Devolve True se veio
    CARACTERE_PARADA; qualquer outra coisa e descartada (avisa no fim)."""
    global _descartados
    pedido = False
    while _entrada.poll(0):
        c = sys.stdin.read(1)
        if c == CARACTERE_PARADA:
            pedido = True
        else:
            _descartados += 1
    return pedido


_descartados = 0


def preparar_rampa(passos):
    """Calcula a rampa antes do movimento (no laco de passos nao se faz conta
    com float, que no MicroPython cria objetos e pode disparar o coletor de
    lixo no meio do movimento).

    Devolve (n, k, tabela): n = micropassos da rampa (acelera nos n primeiros
    e desacelera nos n ultimos); tabela[j] = intervalo em ns usado nos
    micropassos j*k ... j*k+k-1 da rampa."""
    if ACELERACAO <= 0:
        return 0, 1, []
    f_max = VELOCIDADE * micropassos_mm          # micropassos/s
    a = ACELERACAO * micropassos_mm              # micropassos/s2
    n = min(int(f_max * f_max / (2 * a)), passos // 2)
    if n <= 0:
        return 0, 1, []
    k = (n + SEGMENTOS_RAMPA - 1) // SEGMENTOS_RAMPA
    tabela = []
    for j in range((n + k - 1) // k):
        meio = j * k + k / 2                     # micropasso no meio do degrau
        f = min(math.sqrt(2 * a * meio), f_max)  # v^2 = 2 a s
        tabela.append(int(1e9 / f))
    return n, k, tabela


def duracao_prevista_s(passos, n, k, tabela, cruzeiro_ns):
    soma = 0
    for j, ns in enumerate(tabela):
        soma += ns * min(k, n - j * k)
    return (2 * soma + (passos - 2 * n) * cruzeiro_ns) / 1e9


def mover(distancia_mm):
    global posicao_mm, interrompido, _descartados

    if not habilitado:
        print("ERRO: driver desabilitado. Use EN antes de mover.")
        return

    if distancia_mm == 0:
        print("Distancia zero.")
        return

    if limites_ativos() and estado_posicao != "C":
        print("ERRO: posicao nao confirmada; com limites ligados o motor nao se move. "
              "Use ZERO no ponto de referencia ou CONF para aceitar %.4f mm." % posicao_mm)
        interrompido = True
        return

    sinal = 1 if distancia_mm > 0 else -1
    # destino real (depois de arredondar para micropassos inteiros)
    if not destino_permitido(posicao_mm + sinal * round(abs(distancia_mm) * micropassos_mm)
                             / micropassos_mm):
        interrompido = True        # cancela o resto da sequencia
        return
    if sinal > 0:
        direcao.value(SENTIDO_PADRAO)
    else:
        direcao.value(1 - SENTIDO_PADRAO)

    distancia = abs(distancia_mm)
    passos = round(distancia * micropassos_mm)
    distancia_comandada = passos / micropassos_mm

    print("\nMovimento iniciado")
    print("Distancia solicitada: %.6f mm" % distancia_mm)
    print("Micropassos: %d" % passos)
    print("Distancia quantizada: %.6f mm" % (sinal * distancia_comandada))
    if passos == 0:
        print("Movimento concluido | Posicao atual: %.4f mm" % posicao_mm)
        return

    # ---- tudo o que usa float e calculado aqui, antes de mover ----
    n_rampa, k_rampa, rampa = preparar_rampa(passos)
    cruzeiro_ns = int(1e9 / (VELOCIDADE * micropassos_mm))
    prevista = duracao_prevista_s(passos, n_rampa, k_rampa, rampa, cruzeiro_ns)
    # verifica a serial a cada 'bloco' passos (~INTERVALO_VERIFICACAO_MS)
    bloco = max(1, (INTERVALO_VERIFICACAO_MS * 1000) // max(intervalo_step_us, 1))
    _descartados = 0
    feitos = 0
    fim = passos           # diminui se a parada for pedida (desacelera ate parar)
    parando = False
    atrasos = 0
    frac = 0               # resto em ns que ainda nao virou us
    intervalo_us = cruzeiro_ns // 1000
    # marca na flash que um movimento comecou (se o ESP desligar no meio,
    # no proximo inicio a posicao fica incerta)
    salvar_posicao(posicao_mm + sinal * distancia_comandada)
    gc.collect()           # coleta agora, nao no meio do movimento

    sleep_us(10)  # estabilizacao do DIR

    # Cada micropasso tem um horario marcado (t), contado desde o inicio. Se
    # uma volta do laco demora mais, a espera seguinte fica menor e a
    # velocidade media continua a configurada.
    t0 = ticks_us()
    t = t0
    try:
        while feitos < fim:
            i = feitos
            if i and not parando and i % bloco == 0 and parada_pedida():
                parando = True
                # desacelera a partir da velocidade atual (sem rampa: para ja)
                fim = i + min(i, n_rampa, fim - i)
                if feitos >= fim:
                    break
            espera = ticks_diff(t, ticks_us())
            if espera > 0:
                sleep_us(espera)
            elif espera < -intervalo_us:
                # atrasou mais de um intervalo (o ESP nao acompanhou): nao
                # tenta recuperar com passos colados, o que perderia passos
                atrasos += 1
                t = ticks_us()
            step.value(1)
            sleep_us(PULSO_STEP_US)
            step.value(0)
            feitos += 1
            # intervalo ate o proximo micropasso (so inteiros daqui em diante)
            if i < n_rampa:
                ns = rampa[i // k_rampa]
            elif fim - 1 - i < n_rampa:
                ns = rampa[(fim - 1 - i) // k_rampa]
            else:
                ns = cruzeiro_ns
            intervalo_us = ns // 1000
            frac += ns % 1000
            if frac >= 1000:
                frac -= 1000
                intervalo_us += 1
            t = ticks_add(t, intervalo_us)
    finally:
        # Atualiza a posicao usando o deslocamento real executado (tambem se
        # o movimento for parado, inclusive por Ctrl-C)
        posicao_mm += sinal * feitos / micropassos_mm
        salvar_posicao()

    duracao = ticks_diff(ticks_us(), t0) / 1e6
    if _descartados:
        print("AVISO: %d caractere(s) recebidos durante o movimento foram ignorados." % _descartados)
    if atrasos:
        print("AVISO: %d micropasso(s) atrasaram mais de um intervalo: o ESP nao acompanhou "
              "esta velocidade." % atrasos)
    if duracao > 0:
        print("Duracao: %.3f s (prevista %.3f s) | velocidade media %.3f mm/s"
              % (duracao, prevista, feitos / micropassos_mm / duracao))
    if feitos < passos:
        interrompido = True
        print("Movimento interrompido apos %d de %d micropassos | Posicao atual: %.4f mm"
              % (feitos, passos, posicao_mm))
    else:
        print("Movimento concluido | Posicao atual: %.4f mm" % posicao_mm)


def mover_para(alvo_mm):
    """Move para uma coordenada absoluta em relacao ao zero."""
    deslocamento = alvo_mm - posicao_mm
    mover(deslocamento)


# ==========================================
# INTERPRETADOR DE COMANDOS
# ==========================================

def mostrar_status():
    p = (ms1.value(), ms2.value(), ms3.value())
    print("--- STATUS ---")
    print("Driver:", "HABILITADO" if habilitado else "DESABILITADO")
    print("Posicao atual: %.4f mm" % posicao_mm)
    print(descrever_posicao())
    print("Micropasso: 1/%d (MS1=%d MS2=%d MS3=%d)" % (MICROPASSO, p[0], p[1], p[2]))
    print("Resolucao: %.2f micropassos/mm" % micropassos_mm)
    print("Velocidade: %.3f mm/s" % VELOCIDADE)
    if ACELERACAO > 0:
        print("Aceleracao: %.1f mm/s2 (rampa de %.3f mm)"
              % (ACELERACAO, VELOCIDADE * VELOCIDADE / (2 * ACELERACAO)))
    else:
        print("Aceleracao: sem rampa")
    print("Intervalo entre pulsos: %d us" % intervalo_step_us)
    if limites_ativos():
        print("Limites: %.4f a %.4f mm" % (LIMITE_MIN, LIMITE_MAX))
        if not LIMITE_MIN <= posicao_mm <= LIMITE_MAX:
            print("AVISO: a posicao atual esta fora dos limites.")
    else:
        print("Limites: desligados")


def status_maquina():
    """Linha para a interface do PC (nao precisa ser lida por pessoas):
    @ST,<habilitado 0/1>,<posicao mm>,<micropasso>,<velocidade mm/s>,<aceleracao mm/s2>,
        <limite min mm>,<limite max mm>,<posicao C/S/I>
    limites: "-" quando desligados; posicao: C confirmada, S salva (falta
    confirmar), I incerta (ver estado_posicao)"""
    if limites_ativos():
        lim = "%.4f,%.4f" % (LIMITE_MIN, LIMITE_MAX)
    else:
        lim = "-,-"
    print("@ST,%d,%.4f,%d,%.3f,%.1f,%s,%s"
          % (1 if habilitado else 0, posicao_mm, MICROPASSO, VELOCIDADE, ACELERACAO, lim,
             estado_posicao))


def mostrar_ajuda():
    print("--- COMANDOS ---")
    print("EN                    habilita o driver")
    print("DIS                   desabilita o driver")
    print("ZERO                  define o ponto atual como zero (0.0 mm)")
    print("CONF                  confirma a posicao carregada da flash apos reiniciar")
    print("DIST,<mm>             move distancia relativa (negativo inverte)")
    print("POS,<mm>              move para posicao absoluta em relacao ao zero")
    print("MP,<divisor>          micropasso: 1, 2, 4, 8, 16")
    print("MP,<ms1>,<ms2>,<ms3>  micropasso pelos pinos MS (ex: MP,1,0,0)")
    print("VEL,<mm/s>            define a velocidade")
    print("ACC,<mm/s2>           define a aceleracao da rampa (0 = sem rampa)")
    print("LIM,<min>,<max>       limites de curso em mm (em relacao ao zero)")
    print("LIM,OFF               desliga os limites; LIM sozinho mostra os atuais")
    print("STATUS                mostra configuracao e posicao")
    print("HELP                  mostra esta ajuda")
    print("Use ';' para encadear: ZERO;DIST,15;POS,0")
    print("%s (sozinho, sem Enter) para o movimento em andamento (desacelerando pela" % CARACTERE_PARADA)
    print("                      rampa) e cancela o resto da sequencia; a posicao fica")
    print("                      onde o motor parou")


def executar(comando):
    global VELOCIDADE, ACELERACAO, LIMITE_MIN, LIMITE_MAX, estado_posicao

    # Um CARACTERE_PARADA que chegou depois do fim do movimento fica no
    # comeco da proxima linha: e ignorado.
    comando = comando.strip().lstrip(CARACTERE_PARADA)
    partes = [p.strip() for p in comando.upper().split(",")]
    nome = partes[0]
    args = partes[1:]

    if nome == "EN":
        habilitar(True)
        salvar_config()
        print("OK: driver habilitado")

    elif nome == "DIS":
        habilitar(False)
        salvar_config()
        print("OK: driver desabilitado")

    elif nome == "ZERO":
        zerar_posicao()
        print("OK: posicao atual definida como 0.0000 mm")

    elif nome == "CONF":
        if estado_posicao == "C":
            print("OK: posicao ja estava confirmada (%.4f mm)" % posicao_mm)
        else:
            estado_posicao = "C"
            print("OK: posicao %.4f mm confirmada" % posicao_mm)

    elif nome == "DIST":
        if len(args) != 1:
            print("ERRO: uso -> DIST,<mm>")
            return
        mover(float(args[0]))

    elif nome == "POS":
        if len(args) != 1:
            print("ERRO: uso -> POS,<mm>")
            return
        mover_para(float(args[0]))

    elif nome == "MP":
        if len(args) == 1:
            divisor = int(args[0])
            if divisor not in TABELA_MS:
                print("ERRO: divisor invalido. Use 1, 2, 4, 8 ou 16.")
                return
            aplicar_micropasso(divisor)

        elif len(args) == 3:
            pinos = tuple(int(a) for a in args)
            if any(p not in (0, 1) for p in pinos):
                print("ERRO: MS1, MS2 e MS3 devem ser 0 ou 1.")
                return
            aplicar_micropasso(TABELA_MS_INV[pinos], pinos)

        else:
            print("ERRO: uso -> MP,<divisor> ou MP,<ms1>,<ms2>,<ms3>")
            return

        if not validar_velocidade(VELOCIDADE):
            print("AVISO: velocidade atual inviavel neste micropasso. Reduza com VEL.")
        salvar_config()
        print("OK: micropasso 1/%d (%.2f micropassos/mm)" % (MICROPASSO, micropassos_mm))

    elif nome == "VEL":
        if len(args) != 1:
            print("ERRO: uso -> VEL,<mm/s>")
            return
        v = float(args[0])
        if not validar_velocidade(v):
            print("ERRO: velocidade fora do limite (max %.1f mm/s ou rapida demais)." % VELOCIDADE_MAX)
            return
        VELOCIDADE = v
        recalcular()
        salvar_config()
        print("OK: velocidade %.3f mm/s" % VELOCIDADE)

    elif nome == "ACC":
        if len(args) != 1:
            print("ERRO: uso -> ACC,<mm/s2> (0 = sem rampa)")
            return
        a = float(args[0])
        if a != 0 and not ACELERACAO_MIN <= a <= ACELERACAO_MAX:
            print("ERRO: aceleracao fora do limite (0 ou de %.1f a %.0f mm/s2)."
                  % (ACELERACAO_MIN, ACELERACAO_MAX))
            return
        ACELERACAO = a
        salvar_config()
        if a > 0:
            print("OK: aceleracao %.1f mm/s2" % a)
        else:
            print("OK: aceleracao 0 (sem rampa)")

    elif nome == "LIM":
        if len(args) == 0:
            if limites_ativos():
                print("Limites: %.4f a %.4f mm" % (LIMITE_MIN, LIMITE_MAX))
            else:
                print("Limites: desligados")
            return
        if len(args) == 1 and args[0] == "OFF":
            LIMITE_MIN = LIMITE_MAX = None
            salvar_config()
            print("OK: limites desligados")
            return
        if len(args) != 2:
            print("ERRO: uso -> LIM,<min>,<max> ou LIM,OFF")
            return
        a, b = float(args[0]), float(args[1])
        if not (abs(a) < 1e6 and abs(b) < 1e6):     # recusa nan e inf
            print("ERRO: limites invalidos.")
            return
        if not a < b:
            print("ERRO: o limite minimo deve ser menor que o maximo.")
            return
        LIMITE_MIN, LIMITE_MAX = a, b
        salvar_config()
        print("OK: limites %.4f a %.4f mm" % (a, b))
        if not a <= posicao_mm <= b:
            print("AVISO: a posicao atual (%.4f mm) esta fora dos limites." % posicao_mm)

    elif nome == "STATUS":
        mostrar_status()

    elif nome == "HELP":
        mostrar_ajuda()

    elif nome == "":
        pass

    else:
        print("ERRO: comando desconhecido '%s'. Digite HELP." % nome)


# ==========================================
# INICIO
# ==========================================
carregar_config()
carregar_posicao()
aplicar_micropasso(MICROPASSO)
habilitar(HABILITADO_INICIAL)

print("\n=== CONTROLE LINEAR NEMA17 ===")
mostrar_status()
print("Digite HELP para ver os comandos.\n")
status_maquina()

while True:
    try:
        linha = input("> ")

        interrompido = False
        for cmd in linha.split(";"):
            try:
                executar(cmd)
            except ValueError:
                print("ERRO: valor numerico invalido em '%s'." % cmd.strip())
            except Exception as e:
                # Qualquer outro erro: avisa, cancela o resto da sequencia e
                # continua rodando (nao cai no REPL com o driver no ar).
                print("ERRO: falha inesperada em '%s': %s: %s"
                      % (cmd.strip(), type(e).__name__, e))
                interrompido = True
            if interrompido:
                print("Sequencia cancelada.")
                break
        status_maquina()

    except KeyboardInterrupt:
        habilitar(False)
        salvar_config()
        print("\nDriver desabilitado.")
        break
    except Exception as e:
        # erro fora de um comando (ex.: na leitura da serial): segue rodando
        print("ERRO: falha inesperada: %s: %s" % (type(e).__name__, e))