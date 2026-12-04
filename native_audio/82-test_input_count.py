"""Pruebas de las 4 entradas de micrófono y línea (sin Qt: se lee el código fuente).

Comprueban las reglas que no deben romperse: atajos únicos y sin tocar los
tres históricos, ranuras del detector de tonos sin choques (la URL es la 13) y
que no quede ningún bucle fijo de 3 entradas en main_app.py.
"""
import ast
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = open(os.path.join(ROOT, "main_app.py"), encoding="utf-8").read()


def load_helpers():
    tree = ast.parse(SRC)
    wanted = {"INPUT_COUNT", "_INPUT_SHORTCUTS", "input_shortcut", "line_tone_slot", "line_for_tone_slot"}
    nodes = []
    for node in tree.body:
        names = set()
        if isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
        elif isinstance(node, ast.FunctionDef):
            names = {node.name}
        if names & wanted:
            nodes.append(node)
    scope = {}
    exec(compile(ast.Module(nodes, []), "main_app_helpers", "exec"), scope)
    return scope


class InputCountTests(unittest.TestCase):
    def setUp(self):
        self.h = load_helpers()

    def test_four_inputs(self):
        self.assertEqual(self.h["INPUT_COUNT"], 4)

    def test_no_fixed_three_loops_left(self):
        self.assertNotIn("range(1, 4)", SRC)

    def test_logical_shortcut_order(self):
        f = self.h["input_shortcut"]
        self.assertEqual([f("mic", i) for i in (1, 2, 3, 4)],
                         ["Ctrl+Shift+1", "Ctrl+Shift+2", "Ctrl+Shift+3", "Ctrl+Shift+4"])
        self.assertEqual([f("line", i) for i in (1, 2, 3, 4)],
                         ["Ctrl+Shift+5", "Ctrl+Shift+6", "Ctrl+Shift+7", "Ctrl+Shift+8"])

    def test_shortcuts_unique(self):
        f = self.h["input_shortcut"]
        keys = [f(k, i) for k in ("mic", "line") for i in range(1, 5)]
        self.assertEqual(len(keys), len(set(keys)))

    def test_help_text_matches_shortcuts(self):
        self.assertIn("Ctrl+Mayús+1 a 4 activa o desactiva los micrófonos 1 a 4.", SRC)
        self.assertIn("Ctrl+Mayús+5 a 8 controla las líneas de entrada 1 a 4.", SRC)

    def test_shortcuts_do_not_clash_with_other_bindings(self):
        used = self.h["_INPUT_SHORTCUTS"].values()
        others = re.findall(r'"(Ctrl\+Shift\+[0-9A-Z])"', SRC)
        for key in used:
            self.assertEqual(others.count(key), 1, key)  # solo la tabla de entradas

    def test_tone_slots(self):
        slot, back = self.h["line_tone_slot"], self.h["line_for_tone_slot"]
        self.assertEqual([slot(i) for i in (1, 2, 3, 4)], [10, 11, 12, 14])
        self.assertEqual(slot(0), -1)
        self.assertEqual(slot(5), -1)
        self.assertNotIn(13, [slot(i) for i in range(0, 8)])
        for number in (1, 2, 3, 4):
            self.assertEqual(back(slot(number)), number)
        self.assertEqual(back(13), 0)
        self.assertEqual(back(9), 0)
        self.assertEqual(back(15), 0)

    def test_tone_slot_bounds_allow_line_four(self):
        self.assertIn("0 <= slot <= 14", SRC)
        self.assertNotIn("slot <= 13", SRC)


if __name__ == "__main__":
    unittest.main()
