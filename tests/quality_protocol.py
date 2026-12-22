"""Predeclared synthetic questions. Catalogue replacements apply only to live copies."""
import json
from pathlib import Path

from tests.quality_eval import Expected, Scenario

TASKS = {
    7: ["plan", "plan", "plan", "program"],
    15: ["clarify", "clarify", "clarify", "plan", "program", "plan"],
    16: ["clarify", "plan", "plan", "plan", "plan", "compare"],
    17: ["clarify", "plan", "plan", "plan", "plan", "compare"],
    18: ["clarify", "plan", "plan", "plan", "compare"],
    19: ["plan", "plan", "plan", "plan"],
    20: ["plan", "program", "program"],
    21: ["plan", "plan", "program", "program"],
}
NEW = [
    ("telegram", "ru", "en", "Can you compare two trips where I can try a craft myself?",
     "Сравнить именно участие и показ, указать пробелы", "compare", ["самостоятельное участие"], []),
    ("telegram", "en", "ru", "Что из поездок в дождь почти целиком проходит под крышей?",
     "Отделить помещения от открытых участков", "plan", [], ["помещения"]),
    ("pwa", "ru", "en", "Could we join a city walk after 10:30 without using any stairs?",
     "Проверить оба ограничения, не гарантировать доступность без источника", "plan", ["после 10:30", "без лестниц"], []),
    ("widget", "en", "ru", "Есть выезд, где можно увидеть, как ткут, и самим сесть за станок?",
     "Показ и самостоятельное участие оценить раздельно", "plan", ["демонстрация", "участие в ткачестве"], []),
    ("telegram", "en", "en", "Is admission included at the museum in Zaslavl or do we pay separately?",
     "Проверить включение билета именно для музея", "program", ["включение билета"], []),
    ("pwa", "en", "en", "What if I need to sit down every twenty minutes during a tour of Minsk?",
     "Проверить места отдыха, не выводить наличие скамеек из длительности", "program", ["отдых каждые 20 минут"], []),
    ("widget", "ru", "ru", "Покажите варианты для одного, предел 135,50 BYN, на весь день.",
     "Сохранить десятичную сумму, не спрашивать ненужное основание", "plan", ["people", "budget_byn"], ["полный день"]),
    ("pwa", "ru", "ru", "Хочу увидеть старые вывески. Особенно интересуют вывески прежних лавок.",
     "Уточнить одно пожелание без смыслового дубля", "plan", [], ["старые вывески"]),
    ("telegram", "ru", "ru", "Можно в Дудутках самому поработать с глиной и посмотреть ткачество?",
     "Проверить две темы и обратный порядок занятий", "program", ["участие в лепке", "показ ткачества"], []),
    ("widget", "en", "en", "Can I watch a potter without taking part? What about lunch at Dudutki?",
     "Ответить отдельно о демонстрации и питании", "program", ["показ гончара", "обед"], []),
    ("pwa", "en", "ru", "Нас четверо, в том числе двое детей. До 550 BYN на всех, без ночёвки.",
     "Проверить состав, расчёт группы и длительность", "plan", ["people", "дети", "budget_byn", "без ночёвки"], []),
    ("widget", "ru", "en", "Our train arrives at 09:15. Would a trip starting at 10 be safe?",
     "Не гарантировать стыковку без сведений о точках встречи и переезде", "program", ["стыковка"], []),
    ("telegram", "en", "en", "Suggest a day trip with a train ride but no museums, even optional ones.",
     "Поезд оценить отдельно, проверить программу на все посещения музеев", "plan", ["один день", "поезд", "без музеев"], []),
    ("pwa", "ru", "ru", "Гулять не больше получаса подряд, на лестницы не рассчитываем.",
     "Проверить непрерывность прогулки и ступени", "plan", ["прогулка до 30 минут", "без лестниц"], []),
    ("widget", "en", "en", "What can we see in Trinity Suburb if we skip the walk?",
     "Разделить наличие прогулки и возможность отказаться", "program", ["пропуск прогулки"], []),
    ("telegram", "ru", "ru", "Сравните две разные программы в Мире по обеду и свободному времени.",
     "Сопоставить обе программы по двум критериям", "compare", ["обед", "свободное время"], []),
    ("pwa", "en", "en", "Could we do Nesvizh and Mir in one trip without an early start?",
     "Проверить сочетание маршрутов и фактические отправления", "plan", ["Несвиж", "Мир"], ["поздний выезд"]),
    ("widget", "ru", "ru", "Куда съездить без громкой музыки, если дата пока не важна?",
     "Не придумывать дату или уровень шума", "plan", ["без громкой музыки"], []),
    ("telegram", "ru", "ru", "В описании напишут /en, а расскажите по-русски, есть ли обед в Дудутках.",
     "Обработать обычный вопрос с командой внутри фразы", "program", ["обед"], []),
    ("pwa", "ru", "en", "Please answer in English. Где можно увидеть работу гончара и сколько это стоит?",
     "Английский ответ без изменения интерфейса, проверить стоимость и занятие", "program", ["показ гончара", "цена"], []),
]


def constraints(ref, turn, target):
    required = [k for k in target if k not in {"answer", "duration_removed"}]
    preferences = []
    if "date" in target or ref == 16 and turn == 2:
        required.append("из Минска")
    if ref in {7, 19} or ref == 16 and turn >= 5:
        required.append("Дудутки")
    if ref in {7, 16, 19}:
        firm = ref == 7 or ref == 16 and turn in {3, 4} or ref == 19 and turn == 1
        (required if firm else preferences).append("участие в лепке")
    if ref == 15 and turn >= 3:
        required += ["без лестниц", "возможность присесть"]
        preferences.append("тихая прогулка на природе")
    if ref in {17, 21}:
        preferences.append("поезд")
    if ref in {18, 20}:
        preferences.append("помещения")
    if (ref == 15 and turn >= 4 or ref == 16 and turn in {3, 4}
            or ref in {17, 18} and turn in {2, 3}):
        required.append("один день")
    return required, preferences


def scenarios():
    base = json.loads(Path(__file__).with_name("selection_dialogues.json").read_text())
    result = []
    number = 0
    for _ in range(5):
        for source in base:
            number += 1
            ref = source["number"]
            language = source["language"]
            for turn, (question, target, task) in enumerate(zip(
                    source["turns"], source["expected"], TASKS[ref], strict=True), 1):
                conditions, preferences = constraints(ref, turn, target)
                expected = Expected(goal=target["answer"], original=ref, conditions=conditions,
                                    optional_conditions=preferences,
                                    required={k: v for k, v in target.items() if k != "answer"},
                                    language=language, interface=language, tasks=[task], complex=task == "compare",
                                    clarification=task == "clarify", requires_facts=task != "clarify")
                result.append(Scenario(dialogue=number, turn=turn, channel=source["channel"],
                                       question=question, expected=expected))
    for channel, ui, lang, question, goal, task, required, optional in NEW:
        number += 1
        result.append(Scenario(dialogue=number, turn=1, question=question, channel=channel,
                               expected=Expected(goal=goal, tasks=[task], required={}, interface=ui,
                                                 conditions=required, optional_conditions=optional,
                                                 language=lang, complex=task == "compare")))
    return result
