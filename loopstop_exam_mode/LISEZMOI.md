# Desactiver le mode examen au branchement - Graph 35+E II

Tu lances le script quand tu veux ; tant qu'il tourne, chaque calc branchee
en **Cle USB** sort du mode examen toute seule. Tu fermes la fenetre (ou
Ctrl+C) et il n'y a plus rien qui tourne. Pas de demarrage auto, pas de log.

## Lancer

```powershell
powershell -ExecutionPolicy Bypass -File loopstop_exam_mode\lever_mode_examen.ps1
```

Puis : branche la calc et choisis **Cle USB** sur la calc (seule etape a la
main). Le script affiche "Echange fait" et la LED s'eteint.

## Avec CalcIA

Les deux vont ensemble. Le script ne touche qu'au mode Cle USB : quand la calc
est branchee en mode CalcIA, il la laisse tranquille, et il ne prend pas la
liaison USB au serveur CalcIA. En mode examen la calc bloque les add-ins, donc :

1. branche en Cle USB avec ce script lance -> mode examen desactive ;
2. ejecte, debranche, lance CalcIA sur la calc, rebranche -> ca marche.

Avec `-UneFois`, le script s'arrete apres la premiere calc.

## Ce qu'il fait

La calc quitte le mode examen quand un vrai PC ecrit sur son lecteur. A chaque
branchement, le script :

1. cree le dossier `_CIATMP1`
2. le supprime
3. cree le dossier `_CIATMP2`
4. le supprime (rangement)

Il ne touche a rien d'autre que ces deux dossiers.

## Mettre la calc en mode examen (pour tester)

Calc eteinte, appuyer en meme temps sur **COS**, **7** et **AC/ON**, puis
valider avec **F1**. La LED clignote.
