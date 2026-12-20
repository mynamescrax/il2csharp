from types import SimpleNamespace as NS

from il2cpp.expr import Expr
from il2cpp.terminal_effect import terminal_statement


def test_terminal_call_runs_even_when_an_identical_call_precedes_it():
    text = 'this.Poll()'
    recv = Expr('this', (1, 0x12 << 16), 'obj')
    events = [(0x200, text + ';')]
    lift = NS(meta=NS(methods=[NS(name='Poll', declaring=1)]), il=NS(_closed_type_key=lambda t: (0x12, 1, 0)),
              _cur_ip=0x300, emit=lambda ip, s, asm: events.append((ip, s)))
    assert terminal_statement(lift, (0, None), 0, text, recv)
    assert events == [(0x200, text + ';'), (0x300, text + ';')]
