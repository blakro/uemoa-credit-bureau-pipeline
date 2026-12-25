"""Chargement de bout en bout : toutes les déclarations générées doivent entrer en base.

Joué sur une base SQLite en mémoire, pour être vérifié partout ; le test
d'intégration MySQL de ``test_validation.py`` couvre le moteur de production.
"""

from __future__ import annotations

import io

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from bic.generator.anomalies import assembler_declarations, injecter_anomalies
from bic.generator.export_xml import construire_arbre_xml
from bic.generator.profiles import get_declarant_profiles
from bic.generator.synthetic import generer_jeu_de_donnees
from bic.models import Base, Declarant, Situation, TypeEtablissement
from bic.validation.engine import valider_et_charger


def test_chaque_contrat_accepte_est_en_base() -> None:
    """Aucune anomalie n'interrompt le chargement, et « accepté » veut dire « enregistré »."""
    profils = get_declarant_profiles()
    jeu = generer_jeu_de_donnees(profiles=profils, seed=42, n_emprunteurs=600, n_contrats=1000)
    declarations, _ = injecter_anomalies(assembler_declarations(jeu), profils, seed=42)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for profil in profils:
            session.add(
                Declarant(
                    code_declarant=profil.code_declarant,
                    raison_sociale=profil.raison_sociale,
                    type_etablissement=TypeEtablissement(profil.type_etablissement),
                    pays=profil.pays,
                    date_agrement=profil.date_agrement,
                )
            )
        session.commit()

        acceptes = 0
        for declaration in declarations:
            buf = io.BytesIO()
            construire_arbre_xml(declaration).write(buf, encoding="utf-8", xml_declaration=True)
            rapport = valider_et_charger(
                session,
                buf.getvalue(),
                {p.code_declarant for p in profils},
                code_declarant_attendu=declaration.code_declarant,
            )
            acceptes += rapport.nombre_contrats_acceptes + rapport.nombre_contrats_reserve

        assert acceptes > 0
        assert session.query(Situation).count() == acceptes
