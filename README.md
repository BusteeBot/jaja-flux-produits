# Flux produits Jajā Boutique

Flux CSV public (UTF-8), en euros, pour le flux programmé de X Shopping Manager.

URL : https://raw.githubusercontent.com/BusteeBot/jaja-flux-produits/main/flux-x.csv

Une ligne correspond à une variante publiée sur https://www.jajaboutique.fr.

Génération locale (Python 3, bibliothèque standard uniquement) :

```bash
python3 generer_flux.py
```

Après génération, enregistrer et pousser `flux-x.csv` pour publier les changements.
La mise à jour automatique quotidienne n'est pas encore activée.

Le script lit uniquement le catalogue public du marché français. Il ne modifie pas la boutique Shopify.
