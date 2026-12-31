"""Function words: they join a sentence and say nothing about its subject.

A search does not count them as a match. How often a word occurs cannot replace the list: a
bot with a few dozen memories holds "my" or "did" as rarely as the word that matters.

A word of one language that names a thing in another one is left out, such as the French "car"
or the German "hat". The German "die" is listed all the same: it is in most German rows, and
seldom the only word an English query is about. Spellings count: "für" is listed, "fur" is not.

A language that is not listed keeps its words, so a search in it matches too much, not too little.
"""

from __future__ import annotations

_ENGLISH = """
about after again all also am an and any are aren as at be because been before being but by can
could couldn did didn do does doesn doing don done each ever every for from get got had hadn has
hasn have haven having he her here hers him his how if in into is isn it its just let ll many me
might more most much must my no nor not now of off on or our ours out over please re shall she
should shouldn so some such than thanks that the their theirs them then there these they this
those to too under until up us ve very was wasn we were weren what when where which while who
whom whose why will with would wouldn yes yet you your yours
"""
_GERMAN = """
aber alle als am auch auf aus bei bis bist bitte da damit dann das dass dein deine dem den denn
der des dich die dir doch du durch ein eine einem einen einer eines er es euch euer für gegen gibt
habe haben hast hatte hatten hier ich ihm ihn ihnen ihr ihre ihrem ihren im ist ja jede jeden
jeder jedes jetzt kann kannst kein keine keinen können könnte mein meine meinem meinen meiner
mich mir mit muss müssen nach nicht noch nur ob oder ohne schon sehr sein seine sich sie sind so
soll sollen um und uns unser unsere unserem unseren unserer vom von vor wann warum was weil
welche welchem welchen welcher welches wem wen wenn wer werde werden wie wieder wieso wir wird
wo woher wohin wurde wurden zu zum zur zwischen über
"""
_FRENCH = """
as au aux avait avec avez avons ce ces cet cette ceux combien comme comment dans de depuis des
donc du elle elles en est et faire fait il ils je la le les leur leurs lui ma mais mes moi mon
ne nos notre nous ont où par pas peut peux plus pourquoi pouvez puis qu quand que quel quelle
quelles quels qui quoi sa sans ses si sommes sont suis ta te tes toi très tu un une vos votre
vous était être
"""
_SPANISH = """
al alguna algunas alguno algunos antes asi así aun aún cada como con cual cuando cuál cuáles
cuándo cuánta cuánto cuántos de del desde donde dónde el ella ellas ellos en entre eres es esa
ese eso esta estas este esto estos estoy está están fue ha hacer han has hasta hay he la las le
les lo los mas me mi mis muy más ni no nos nosotros nuestra nuestro para pero poco por porque
puede puedo pues que quien quién qué se ser si sin sobre su sus sí tambien también te tengo
tiene tienen tu tus un una unas uno unos ya yo él
"""

COMMON_WORDS = frozenset(" ".join((_ENGLISH, _GERMAN, _FRENCH, _SPANISH)).split())
