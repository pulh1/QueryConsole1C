# Архитектура parsergen

## Граница пакета

`tools/parsergen` преобразует combined `.grammar` в два production targets:
канонический BSL-парсер QueryConsole и прямой семантический Python-парсер.
Пакет не знает о Worker, hot reload, runtime 1C или projection-потребителях.
Несколько entrypoints являются несколькими корнями одной grammar, а не
вариантами её семантики.

Единственный authoring format — combined grammar. В нём синтаксис и
декларативная семантика находятся в одном файле: constructors, scalar и
collection bindings, wraps, folds, repeats и constants. Произвольные inline
source actions запрещены ранней диагностикой `arbitrary source actions require
declarative bindings`; renderer не пытается их интерпретировать.

## Общий pipeline

```text
combined .grammar
  -> SourceGrammar
  -> lowering и resolved grammar
  -> FIRST/FOLLOW/SELECT, validation и canonical decision DAG
  -> ParserIr
  -> semantic optimization
  -> ParserExecutionPlan (RecursionPlan и решения по местам применения)
  -> canonical BSL renderer | direct Python renderer
```

`ParserIr` — общее семантическое представление обоих targets. Lowering
создаёт synthetic CFG только для анализа; synthetic productions не становятся
runtime functions. Optimizer работает над общим IR до создания
`RecursionPlan` и сохраняет только доказанные semantic-transparent
преобразования.

`RecursionPlan` строится один раз над финальным optimized `ParserIr`.
Он содержит immutable ссылки на точные IR sites, proven input progress,
result-flow/liveness и при необходимости continuation layout. Eligibility
direct recursion не вычисляется в renderer: BSL и Python только потребляют
sites из общего плана и выражают их средствами целевого языка.

## Результат продукции

В `parser_ir.sequence_result` определено, что возвращает альтернатива
продукции, ветвь декоратора или база левой свёртки. Последний прямой
`ConstructNode` создаёт возвращаемый узел. При его отсутствии `result_index` указывает
на результат операции. Без обоих источников значения нет. У вложенного
`ResolvedRegion`, `ParseBranchValue` и ветви группы со слиянием результата
значение задаёт собственный слот.
Остальные операции по-прежнему исполняются со всеми их эффектами.

`result_analysis.analyze_results` по запросу потребителя вычисляет два
факта для финального IR и проверенного плана исполнения. Первый задаёт
возможные конструкторы результата каждой продукции. Второй перечисляет
получателей поля конкретной обёртки по её `IrSite`. Например, в
`<Seed> Owner => <R>?` при пропуске `R` возвращается исходное значение
`Seed`, и запись `Owner` на этом пути отсутствует. В левой свёртке
результат меняют только шаги с `update_accumulator`.

Анализ следует достижимым ветвям решений и отдельно проверяет, может ли
очередная операция завершиться без ошибки. Если все выходы из группы
ошибочные, последующие операции недостижимы. Ранее выполненные записи
полей сохраняются. Вызов другой продукции считается способным завершиться.
Возможные типы результатов распространяются по связям между продукциями
до неподвижной точки. Пустое множество конструкторов допустимо и для
скалярного значения.

Вложенный конструктор получает собственные поля и оставляет внешний узел
активным после выхода из вложенной последовательности. Слоты продолжения
в `RecursionPlan` описывают один внешний узел. Для последовательностей
с несколькими или вложенными конструкторами остаётся обычная рекурсия.
Отдельное место для начального значения обёртки требуется только при
приостановке самой обёртки.

## Решения и исполнение

При построении `CanonicalDecisionDag` токены группируются сначала по
остаточному состоянию, затем по фактическому дочернему узлу. Вторая
группировка выполняется до интернирования родителя. У каждого узла
проверки есть ровно одно ребро на каждую непосредственную цель. Предикаты
непусты, попарно не пересекаются и покрывают `expected`. Порядок рёбер
задаёт минимальный токен предиката. Ребро с EOF может включать другие
токены, если они приводят к тому же листу. Верификатор проверяет структуру
и отдельно сопоставляет переходы с исходными языками SELECT.

Оптимизатор оценивает число путей до их перечисления. При превышении
лимита сохраняет обычные ветви. Специализировать потребление токена
можно, только если все возможные типы в данной позиции допустимы для
символа. `ConsumeKnownSymbol` сохраняет захват значения и продвижение
курсора. Таргет может проверять конец буфера, но не выбирает тип заново.

`plan_execution` работает с финальным `ParserIr`. Адрес `DecisionSite`
включает место операции и фазу. У левой свёртки различаются выбор
начального значения и выбор шага. Один исход может соответствовать
разным специализированным ветвям. Например, `В` и `НЕ В` могут вести
к одной альтернативе, но только второй путь записывает признак инверсии.
План связывает каждый путь с конкретным телом до запуска парсера.

При одинаковом профиле оба таргета используют одну стратегию размещения.
В пределах бюджета допускается повторить короткий участок в нескольких
местах. При превышении бюджета общие продолжения размещаются по одному
разу в топологическом порядке. Такой переход не создаёт диспетчерского
цикла, который мог бы перехватить выход из повтора. Лимит специализации
и бюджет дублирования решают разные задачи и проверяются независимо.
Глубину вложенных проверок планировщик консервативно оценивает по
глубине последовательностей продукции и величине просмотра. При оценке
выше `max_inline_probe_depth` (по умолчанию 80) он размещает проверки
и продолжения в последовательных блоках с переходами вперёд. Так
вложенные решения не добавляют по `k` уровней отступа к телу каждой
ветви. Ограничение относится к проверкам, а не к глубине рекурсии входа.
`verify_execution_plan` проверяет соответствие плана финальному IR.

Решение читает тип токена при достижении соответствующей проверки.
Ошибка относится к позиции просмотра, а курсор остаётся на месте.
Например, при выборе между `ID '('` и `ID '='` на входе `ID ID`
ошибка указывает на второй токен. В конце ввода сохраняются позиция
EOF и ожидаемые варианты именно этой проверки.
План хранит полный набор ожидаемых токенов в `ErrorTarget.expected`.
Python передаёт его в исключение. BSL перечисляет до трёх вариантов,
а для более широкого выбора сообщает о неожиданном токене или конце
ввода без перечисления всех допустимых вариантов.

## Renderers

В package ровно два production renderer.

- Canonical BSL renderer строит structured BSL из validated decision DAG и
  semantic `ParserIr`; он обслуживает полный достижимый graph от configured
  entrypoints.
- Direct Python renderer создаёт standalone Python module с AST dataclasses,
  обычными production methods, `if`/`while` и локальными continuation stacks
  только для sites из `RecursionPlan`. Generated module не содержит parsergen
  dependency или универсальную parser VM.

Оба renderer используют одни и те же combined semantics, IR, optimized graph
и recursion eligibility. Legacy/hybrid BSL paths, semantic profiles,
owner/scoped effects, `AppendNearestOwner`, projection semantics и selector
`canonical_productions` отсутствуют.

## Канонический BSL target

BSL renderer получает полный `ParserIr` и не использует migration routing.
Его decisions основываются на pairwise-disjoint canonical SELECT languages;
порядок generated conditions не разрешает конфликт. EBNF repeats и direct
left folds остаются structured control flow, а runtime parser не получает
synthetic EBNF productions.

Production artifacts остаются тремя разрешёнными файлами QueryConsole:
`ObjectModule.bsl`, first-symbol template и identifier template. `generate
--check` — read-only freshness gate; отдельный fresh-byte fence фиксирует
точные raw bytes. Изменение production artifacts должно быть самостоятельным
осознанным действием.

Recursive BSL code generation покрыта unit- и byte-fences, но live compilation
в 1C пока не заявляется: финальная проверка в 1C остаётся отдельным pending
gate.

## Проверка

Из корня repository с worktree-local import path:

```powershell
$env:PYTHONPATH = "tools/parsergen/src"
python -B -m pytest -p no:cacheprovider tools/parsergen/tests
python -B -m parsergen validate --config parsergen.toml
python -B -m parsergen generate --config parsergen.toml --check
```

`generate` без `--check` заменяет production artifacts и выполняется только в
задаче, явно разрешающей регенерацию.

Подробное согласованное решение и исторические baselines:
[`2026-09-05-parsergen-minimal-multi-target-design.md`](../superpowers/specs/2026-09-05-parsergen-minimal-multi-target-design.md).
