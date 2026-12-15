import re
import unittest
from dataclasses import replace

from parsergen.canonical_bsl_codegen import generate_canonical_parser
from parsergen.direct_render_analysis import DecisionSite, ExecutionProfile, plan_execution
from parsergen.recursion_plan import IrSite
from tests.test_canonical_bsl_codegen import _build, _build_ir, _function


def _render(grammar: str, k: int = 1) -> str:
    return _function(_build(grammar, k).module_text, "НеТерминалS")


class CanonicalBslDecisionTests(unittest.TestCase):
    def test_named_terminal_and_eof_without_identifier_rows_use_comparisons(self) -> None:
        generated = _build(
            "<S> ::= A?",
            named_predicates={("A",): "A", ("$",): "$"},
        )
        self.assertFalse(generated.identifier_table.rows)
        rendered = _function(generated.module_text, "НеТерминалS")
        self.assertNotIn("ТокенПринадлежитКлассу", rendered)
        self.assertIn('ТокенРешения0 = "A"', rendered)
        self.assertIn("ТокенРешения0 = Неопределено", rendered)

    def test_renderer_caches_first_token_and_nests_second_lookup(self) -> None:
        rendered = _render("<S> ::= A X | A Y | B Z", k=2)

        self.assertEqual(
            rendered.count("ТокенРешения0 = ТипТокенаПросмотра(0);"),
            1,
        )
        self.assertEqual(rendered.count("ТипТокенаПросмотра(1)"), 1)
        self.assertLess(
            rendered.index('ТокенРешения0 = "A"'),
            rendered.index("ТипТокенаПросмотра(1)"),
        )
        self.assertNotIn("DecisionNode", rendered)

    def test_renderer_emits_exact_identifier_token_set(self) -> None:
        rendered = _render("#ID_A ::= ID | WORD\n<S> ::= #ID_A | END")

        self.assertIn('ТокенРешения0 = "ID"', rendered)
        self.assertIn('ТокенРешения0 = "WORD"', rendered)
        self.assertNotIn("ТипТокенаПросмотра(0) =", rendered)

    def test_named_set_candidate_uses_cached_token_and_exact_class(self) -> None:
        generated = _build(
            "#ID_Large ::= A | B | C | D | E | F | G | H | I\n"
            "<S> ::= #ID_Large | END",
            named_predicates={tuple("ABCDEFGHI"): "ID_Large"},
        )
        rendered = _function(generated.module_text, "НеТерминалS")

        self.assertIn(
            'ТокенПринадлежитКлассу(ТокенРешения0, "ID_Large")',
            rendered,
        )
        helper_call = next(
            line for line in rendered.splitlines()
            if "ТокенПринадлежитКлассу" in line
        )
        self.assertNotIn("ТипТокенаПросмотра", helper_call)

    def test_direct_and_deeper_paths_render_the_selected_constructor(self) -> None:
        rendered = _render("<S> ::= @Left A X | @Right A Y | @Other B Z", k=2)
        paths = ((1, "X", "Left"), (1, "Y", "Right"), (0, "B", "Other"))
        for offset, token, action in paths:
            with self.subTest(token=token):
                self.assertRegex(
                    rendered,
                    rf'ТокенРешения{offset} = "{token}" Тогда\s+'
                    rf'ЭтотУзел = ЭлементыМоделиЗапроса\.{action}\(ТекущийТокен\);',
                )

    def test_external_plan_controls_placement_of_shared_lookahead(self) -> None:
        source, parser_ir, entries = _build_ir(
            "<S> ::= <U> | <V>\n"
            "<U> ::= A P X | B P X | B R\n"
            "<V> ::= A P Y | B P Y | A T",
            k=3,
        )
        for budget, copies in ((0, 1), (1000, 2)):
            with self.subTest(budget=budget):
                plan = plan_execution(parser_ir, ExecutionProfile(budget))
                module = generate_canonical_parser(
                    source, parser_ir, entries, plan=plan
                ).module_text
                function = _function(module, "НеТерминалS")
                self.assertEqual(function.count("ТипТокенаПросмотра(2)"), copies)
                self.assertEqual(
                    function.count('ОшибкаОжидаемыеТокены("""X"", ""Y""", 2);'),
                    copies,
                )
                self.assertIn('ОшибкаОжидаемыеТокены("""P"", ""T""", 1);', function)
                self.assertIn('ОшибкаОжидаемыеТокены("""P"", ""R""", 1);', function)
                if budget == 0:
                    self.assertGreater(
                        function.index("ТипТокенаПросмотра(2)"),
                        function.index('ТокенРешения0 = "B"'),
                    )
                    self.assertEqual(function.count("НеТерминалU()"), 1)
                    self.assertEqual(function.count("НеТерминалV()"), 1)

    def test_flat_dispatch_keeps_deeper_probes_guarded_by_state(self) -> None:
        source, parser_ir, entries = _build_ir("<S> ::= A X | A Y | B", k=2)
        plan = plan_execution(parser_ir, ExecutionProfile(max_inline_probe_depth=1))
        module = generate_canonical_parser(source, parser_ir, entries, plan=plan)
        function = _function(module.module_text, "НеТерминалS")
        (state,) = re.findall(r"(Значение\d+) = -1;", function)
        self.assertEqual(function.count(f"Если {state} = "), 4)
        self.assertIn('ОшибкаОжидаемыеТокены("""X"", ""Y""", 1);', function)
        self.assertLess(function.index(f"Если {state} = "), function.index("ТипТокенаПросмотра(1)"))

    def test_nested_dispatch_preserves_outer_state_after_inner_commit(self) -> None:
        # A P X END STOP selects U. Its inner state must not activate the
        # remaining outer entry for A C or B D when END has been consumed.
        source, parser_ir, entries = _build_ir(
            "<S> ::= ((A C | B D) | -= (<U> | <V>) END) STOP\n"
            "<U> ::= A P X | B P X | B R\n"
            "<V> ::= A P Y | B P Y | A T",
            k=3,
        )
        plan = plan_execution(parser_ir, ExecutionProfile(0))
        module = generate_canonical_parser(
            source, parser_ir, entries, plan=plan
        ).module_text
        function = _function(module, "НеТерминалS")
        states = re.findall(r"(Значение\d+) = -1;", function)
        self.assertEqual(len(set(states)), 2)
        before_end, after_end = function.split('Терминал("END");')
        self.assertIn(f"Если {states[1]} = ", before_end)
        self.assertIn(f"Если {states[0]} = ", after_end)
        self.assertNotIn(f"Если {states[1]} = ", after_end)
        self.assertEqual(function.count('Терминал("STOP");'), 1)

    def test_generator_rejects_external_plan_without_production_decision(self) -> None:
        source, parser_ir, entries = _build_ir("<S> ::= A | B")
        plan = plan_execution(parser_ir)
        decisions = dict(plan.decisions)
        del decisions[DecisionSite(IrSite("S", None, ()))]
        with self.assertRaises(ValueError):
            generate_canonical_parser(
                source, parser_ir, entries, plan=replace(plan, decisions=decisions)
            )


if __name__ == "__main__":
    unittest.main()
