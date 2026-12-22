---
name: tydenni-objednavka
description: Postup přípravy týdenní objednávky surovin pro Bistro U Lípy - pořadí kroků, zaokrouhlování na balení, výběr dodavatele, náhrady a kontrola před uložením. Přečti si ho před plánováním.
---

# Týdenní objednávka surovin - postup

## 1. Plán (write_todos)
1. Zjistit svátky v týdnu a potřebu: sub-agent `skladnik` (předej mu týden a URL svátků ze zadání).
2. Až `skladnik` odpoví, vybrat nabídky a náhrady: sub-agent `nakupci` (předej mu celý seznam surovin a množství).
3. Ověřit pravidla v dokumentech (minimální objednávky, závozy) a sestavit řádky.
4. Uložit návrh `draft_order`, projít varování a případně opravit.

## 2. Množství
- Základ je `to_order` z `forecast_needs` (počítá kód). Neprováděj vlastní přepočet prodejů.
- Zavřené dny (státní svátky) už výpočet odečetl. Zmiň je v `summary` s citací směrnice; když skladník svátky neověřil, uveď to v `open_issues`.
- Zaokrouhli na celá balení nahoru.
- Rychle se kazící suroviny (losos, římský salát, žampiony) zaokrouhli dolů, pokud by přebytek byl > 20 % potřeby.
- Uplatni opravy šéfkuchaře z `get_chef_feedback` a zmiň je v `reason`.
- Kapacitu skladu respektuj (např. mrazák max. 40 kg hranolků).

## 3. Dodavatel
- Vyber dostupnou nabídku s nižší cenou za jednotku.
- Hlídej minimální objednávku dodavatele. Malou položku raději přesuň k dodavateli, kde se minimum splní, nebo uveď poplatek z podmínek.

## 4. Náhrady
- Jen když surovina není dostupná u žádného dodavatele.
- Vždy ověř `check_substitute`. Když vrátí `allowed: false`, náhradu nepoužívej.
- U řádku vyplň `substitute_for` a v `reason` uveď citaci receptury nebo podmínek.

## 5. Shrnutí pro šéfkuchaře (`summary`)
- Česky, 5-12 vět: celková částka, zavřené dny, dodavatelé a dny závozu, náhrady, co upraveno podle zpětné vazby, otevřené body.
- Každé tvrzení z dokumentu doplň citací ve tvaru `[zdroj: soubor.md › sekce]`.
