# Antrack · État courant

Mis à jour le 31 décembre 2026. Version Antrack 2.3.1.

Le [manuel utilisateur](../src/antrack/USER_MANUAL.md) est accessible depuis Help → User Manual. Le [changelog](../CHANGELOG.md) regroupe les changements de la version. La recette sur Windows vierge et la qualification des périphériques restent ouvertes.

## Sondes spatiales en 2.3.1

Les demandes de trajectoires envoyées à JPL Horizons délimitent les paramètres contenant des espaces ou des virgules. Les groupes **Active** et **Archived** affichent la date du catalogue Horizons dès le premier téléchargement réussi. Le catalogue local reste disponible hors ligne.

## Cibles personnelles en 2.3.0

- Dans **Target**, le bouton **+ Add object…** est disponible dans les cinq catégories. Pour corriger des coordonnées, cocher **User defined**, faire un clic droit sur la ligne puis choisir **Edit object…**. Le favori reste associé à la cible.
- Une direction Az/El reste fixe à la station. Le suivi RA/Dec compense la rotation terrestre. Pour les objets mobiles, le choix de la source permet d’utiliser Horizons, un identifiant NORAD des groupes configurés ou une série CSV locale ou HTTPS.
- **Tianwen-2 (via Kamoʻoalewa)** utilise la position et le Doppler de l’astéroïde 469219. Cette approximation expire le 1er avril 2027 à 00 h UTC. L’astéroïde reste disponible séparément sous **Solar System**.
- Le [manuel illustré](../src/antrack/USER_MANUAL.md#update-a-saved-position) décrit la modification et le [guide des profils](SETTINGS_PROFILE.md#personal-targets) précise les fichiers à sauvegarder.

Les notes ci-dessous reprennent les étapes précédentes. Le [journal des versions](../CHANGELOG.md) couvre aussi les versions 2.2.5 à 2.2.12.

## Correctifs de la 2.2.4

- Un échec interrompt la répétition du scan et affiche la cause dans l’onglet **Scan**. Un point inaccessible affiche le pointage mesuré, le pointage demandé et la source des limites.
- Les essais avec un flux Soapy et une antenne simulés ont couvert des scans GRID et CROSS avec des profils anciens, ainsi que le refus d’un point en zone interdite.
- Le test de mise à jour du profil vérifie la conservation du `settings.txt` à l’octet près, y compris les limites et vitesses personnalisées, lorsque les réglages livrés évoluent.

## Fonctions de la 2.2.3

- **Motion Diagnostics** permet de zoomer à la molette et de déplacer les courbes. Les graphiques partagent le même axe de temps. En direct, le zoom temporel fige la vue pendant que le journal continue. **Reset View** reprend le défilement. L’onglet vide **Sky / Map** a été retiré.
- Un scan du Soleil en **Tracking relative → GRID → Band power** calcule les largeurs du faisceau après correction de la taille du disque. **Post Process** affiche l’estimation et **Save Solar Result** l’exporte avec les positions mesurées. Les premiers essais utilisent des scans simulés.
- **Solar System** affiche les trajectoires héliocentriques et planétocentriques à une date UTC choisie. Le survol de Neptune par Voyager 2 a été vérifié avec les vecteurs Horizons.
- **Planet term** et **Probe term** peuvent aussi être calculés avec Horizons quand les vecteurs et le Doppler total concordent. Le trajet MRO a été vérifié sur six instants historiques.
- **Before Tracking → Simulate** permet de parcourir le trajet Axis prévu. **Run Rehearsal** enchaîne le déplacement, l’attente et la reprise sur un axe virtuel et permet de vérifier l’arrêt et la perte de position.
- En mode manuel, AxisDriver autorise le dégagement dans le sens opposé à la butée identifiée. Le relâchement du bouton arrête l’axe. Les essais Qt et RS485 simulés couvrent les deux axes. La confirmation sur l’antenne reste ouverte.
- **SDR → IQ Timing** enregistre une trace courte et exporte les horloges déclarées, les instants de réception, les index et la puissance par bloc. **Analyze Step** repère un échelon RF et mesure le retard observé en réception avec un repère monotone local. Les points de scan consignent les métadonnées des premiers et derniers blocs intégrés.
- **RF pointing → Correction Preview** compare les erreurs mesurées à des résidus prédits en excluant du calcul le secteur AZ de chaque scan évalué. **Independent Validation** évalue le modèle avec des sessions distinctes et compatibles.
- Les essais sur banc restent nécessaires pour le repositionnement automatique, la qualification de l’horodatage d’acquisition IQ et l’application de la correction de pointage 3D. Les trois outils de préparation restent en lecture seule vis-à-vis des commandes et corrections d’antenne.

## Fonctions de la 2.2.2

- SR Method 4.1.0 au commit 596a681 et mode core. Contrôle officiel validé.
- AN-PASS-001 validée en simulation sous Python 3.12.10. Recette Axis et SDR en attente du raccordement des appareils. AN-PASS-002 démarrée avec AN-VIS.
- AN-LOG livré. L’interface utilise l’état commun de l’antenne. Les cibles, consignes, erreurs, commandes de suivi et mesures de scan sont enregistrées dans un fichier JSONL versionné sous src/logs/sessions. Les exports CSV restent disponibles.
- AN-REPLAY livré sous Tools → Session Replay. Le curseur pilote les deux jauges et le panneau Selected Target de la fenêtre principale. La fermeture du rejeu restaure les dernières données du direct. Le journal du direct est exclu.
- AN-UI validé par l’utilisateur, avec corrections de l’horloge et de la vue compacte. Compact View est accessible depuis le bandeau supérieur. Le nom de la cible reprend les couleurs de Selected Target et les six relevés AZ/EL accompagnent les jauges. Le flux actif publie sa position sans attendre les prévisions.
- Les sondes visibles du tableau et des favoris demandent leurs trajectoires Horizons en arrière-plan si le cache le requiert. Pass Preview propose 1, 2, 5, 7, 30 ou 365 jours et indique la couverture UTC disponible. Les prévisions étendues ont leur propre cache.
- Selected Target affiche la distance des sondes avec la référence géocentrique ou topocentrique en infobulle. La mise à niveau des caches se fait en arrière-plan. Les prévisions couvertes indiquent quand aucun lever n’est attendu sur 24 h.
- AN-CONFIG livré sous Tools → Settings. L’éditeur sauvegarde les réglages connus et personnalisés, permet d’ajouter les options reconnues absentes et indique la reconnexion ou le redémarrage requis. Les favoris et le Noise Monitor sont modifiables dans les préférences Qt.
- Le Powermeter a été retiré du code et du fichier de configuration local. Le Noise Monitor fournit les mesures de bruit.
- AN-VIS livré. Le profil du site, saisi ou importé, s’applique au redémarrage à la visibilité et aux heures d’AOS et LOS. Pass Preview signale un profil enregistré en attente du redémarrage. Les deux graphiques affichent le profil actif avec un contour orange plein et un remplissage translucide. Other Site permet une prévision indépendante.
- AN-EPH livré. Horizons prévoit les occultations des sondes prises en charge et borne leurs transitions à la minute. Before Tracking affiche les portions occultées. Une fenêtre UTC facultative permet d’utiliser des éphémérides topocentriques à 10 s pendant un survol. La recette utilise MRO et les données du survol terrestre de BepiColombo.
- AN-AXIS validé en simulation. Axis Parameters relit les registres 101 à 109 et affiche les limites effectives, leur provenance et leur âge. Les butées Axis valides s’appliquent par défaut. Les zones de settings.txt prennent le relais si elles sont indisponibles. Before Tracking estime le point d’attente et la reprise. La lecture physique des butées, le déplacement automatique et l’état Waiting target restent à valider sur banc.
- 556 tests passent sous Python 3.12.10. La recette Qt Windows couvre aussi l’entrée SDRBridge, l’affichage en dBFS, le Noise Monitor et le basculement vers Simulation.
- AN-PUBLISH livré pour essais. Selected Target affiche le facteur Doppler descendant et les contributions planète et sonde si les noyaux SPICE permettent de les calculer ensemble. Le serveur de pointage TCP/JSON Lines publie le journal live avec horodatage, fraîcheur et provenance. Il est désactivé par défaut.
- AN-TIME livré pour essais. Tools → Time Sync permet la mesure NTP, les corrections contrôlées Windows et la consultation de l’historique. La désactivation écarte les résultats tardifs. Les corrections réelles restent à qualifier sur un Windows isolé.
- AN-IQ livré pour essais. SDR sélectionne Soapy direct, SDRBridge UDP ou Simulation. Le flux SDBU v2 de rejeu de l’utilisateur a alimenté le spectre, le waterfall et le Noise Monitor. La qualification du SDR physique reste à faire.
- AN-SCAN livré pour essais. Le scan confirme la stabilité avec des positions fraîches puis mesure la puissance ou le SNR sur une nouvelle fenêtre IQ. Le parcours est validé en simulation sous Windows. Soapy direct et SDRBridge UDP permettent aussi les scans en direct avec une synchronisation estimée. Chaque point écarte les échantillons reçus pendant la purge après stabilisation. Le diagnostic de pointage de précision exige un horodatage d’acquisition qualifié. Le rejeu SDRBridge reste disponible pour les affichages SDR. Noise avg. accepte 0 s pour l’affichage instantané. [Preuves AN-SCAN](codex/tasks/2026-12-09_an_scan_001/task_state.yaml)
- AN-PEAK livré pour essais. GRID conserve son raster puis mesure une coupe EL à l’azimut du pic. Le post-traitement affiche la qualité du fit et le repli éventuel. La carte interpolée conserve les points mesurés et les jauges séparent référence, position, offset, écart à la cible et résidu. Les parcours sont validés en simulation Windows. [Preuves AN-PEAK](codex/tasks/2026-12-09_an_peak_001/task_state.yaml)
- AN-MOTION livré pour essais. Motion Diagnostics affiche les mouvements et les ordres en direct et en rejeu. RF pointing analyse la couverture et indique les preuves nécessaires à l’estimation des erreurs. Save Solar Result exporte le résultat et ses mesures en JSON. La correction 3D est reportée. [Preuves AN-MOTION](codex/tasks/2026-12-09_an_motion_001/task_state.yaml)
- Le correctif 2.2.2 rétablit l’activation du flux avec l’adaptateur Soapy de l’installateur. Le chargement des bibliothèques et le parcours de scan ont été vérifiés sous Windows avec un récepteur simulé. L’essai sur RSPdx physique reste à faire.
- AN-SETUP livré pour essais. Setup.exe Windows x64 embarque Python 3.12, Qt, les données initiales et Soapy privé. L’API officielle SDRplay reste séparée. L’ouverture du binaire et le cycle installation, import 2.1.1, mise à jour et désinstallation sont validés dans un profil temporaire. [Preuves AN-SETUP](codex/tasks/2026-12-10_an_setup_001/task_state.yaml)

[Registre des passes](codex/SR_PASSES.yaml) · [Preuves AN-PUBLISH](codex/tasks/2026-12-09_an_publish_001/task_state.yaml) · [Preuves AN-AXIS](codex/tasks/2026-12-09_an_axis_001/task_state.yaml) · [Preuves AN-EPH](codex/tasks/2026-12-09_an_eph_001/task_state.yaml) · [Preuves AN-VIS](codex/tasks/2026-12-09_an_vis_001/task_state.yaml) · [Preuves AN-CONFIG](codex/tasks/2026-12-09_an_config_001/task_state.yaml) · [Preuves AN-UI](codex/tasks/2026-12-08_an_ui_001/task_state.yaml) · [Preuves AN-REPLAY](codex/tasks/2026-12-08_an_replay_001/task_state.yaml) · [Consigne de version](prd/CODEX_PROMPT_NEXT_RELEASE_SR41.md)
