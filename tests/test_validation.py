"""Tests unitaires de la validation XSD, du registre de règles métier et du moteur (phase 3)."""

from __future__ import annotations

import datetime
import io
import re

import pytest

from bic.generator.anomalies import DeclarationBrute
from bic.generator.export_xml import construire_arbre_xml
from bic.models import Contrat, Declarant, Emprunteur, Situation, TypeEtablissement
from bic.validation.engine import RapportValidation, valider_et_charger, valider_fichier
from bic.validation.rules import ContexteFichier, evaluer_regles
from bic.validation.xsd_validator import valider_structure

DECLARANTS_CONNUS = {"BQ000001"}
DATE_ARRETE = datetime.date(2026, 7, 31)


def _champs_emprunteur(**overrides: str) -> dict[str, str]:
    base = {
        "id_emprunteur_source": "EMP000001",
        "type_personne": "PP",
        "nom": "Issoufou",
        "prenom": "Amadou",
        "raison_sociale": "",
        "date_naissance": "1985-04-12",
        "sexe": "M",
        "type_piece": "CNI",
        "numero_piece": "NE-CNI-12345678",
        "nif": "",
        "telephone": "+22790123456",
        "ville": "Niamey",
        "pays": "NE",
    }
    base.update(overrides)
    return base


def _champs_contrat(**overrides: str) -> dict[str, str]:
    base = {
        "id_contrat_source": "CNT000001",
        "id_emprunteur_source": "EMP000001",
        "type_credit": "moyen_terme",
        "date_octroi": "2024-01-15",
        "date_echeance": "2026-01-15",
        "montant_octroye": "1000000.00",
        "devise": "XOF",
        "taux_interet": "8.50",
        "periodicite": "mensuelle",
        "type_garantie": "aucune",
        "montant_garantie": "0.00",
        "date_arrete": "2026-07-31",
        "encours": "400000.00",
        "montant_impaye": "0.00",
        "jours_retard": "0",
        "classification": "sain",
    }
    base.update(overrides)
    return base


def _xml_declaration(declaration: DeclarationBrute) -> bytes:
    arbre = construire_arbre_xml(declaration, horodatage="2026-08-01T00:00:00+00:00")
    buf = io.BytesIO()
    arbre.write(buf, encoding="utf-8", xml_declaration=True)
    return buf.getvalue()


def _declaration_propre() -> DeclarationBrute:
    return DeclarationBrute(
        code_declarant="BQ000001",
        date_arrete=DATE_ARRETE,
        emprunteurs=[_champs_emprunteur()],
        contrats=[_champs_contrat()],
    )


# ============================= xsd_validator =============================


def test_fichier_propre_passe_la_validation_xsd() -> None:
    """Un fichier de déclaration conforme ne doit produire aucun rejet structurel."""
    assert valider_structure(_xml_declaration(_declaration_propre())) == []


def test_devise_non_xof_rejetee_par_xsd() -> None:
    """Une devise hors énumération (≠ XOF) doit être détectée structurellement (code E006)."""
    declaration = _declaration_propre()
    declaration.contrats[0]["devise"] = "EUR"
    rejets = valider_structure(_xml_declaration(declaration))
    assert any(r.code == "E006" for r in rejets)


def test_telephone_invalide_rejete_par_xsd() -> None:
    """Un téléphone hors format doit être détecté structurellement, sous le code E014."""
    declaration = _declaration_propre()
    declaration.emprunteurs[0]["telephone"] = "0612345678"
    rejets = valider_structure(_xml_declaration(declaration))
    assert any(r.code == "E014" for r in rejets)


def test_personne_morale_avec_champs_vides_passe_la_validation_xsd() -> None:
    """Les champs conditionnellement vides (nom, numero_piece pour une PM) ne sont pas rejetés."""
    declaration = _declaration_propre()
    declaration.emprunteurs[0] = _champs_emprunteur(
        type_personne="PM",
        nom="",
        prenom="",
        raison_sociale="Sahel Distribution SARL",
        date_naissance="",
        sexe="",
        type_piece="",
        numero_piece="",
        nif="NE12345678",
    )
    assert valider_structure(_xml_declaration(declaration)) == []


# ============================= rules =============================


def _contexte(**overrides: object) -> ContexteFichier:
    base = {
        "declarants_connus": DECLARANTS_CONNUS,
        "ids_emprunteurs_connus": {"EMP000001"},
        "date_reference": DATE_ARRETE,
    }
    base.update(overrides)
    return ContexteFichier(**base)  # type: ignore[arg-type]


def test_e001_champ_obligatoire_vide_detecte() -> None:
    champs = _champs_emprunteur(nom="")
    constats = evaluer_regles("emprunteur", champs["id_emprunteur_source"], champs, _contexte())
    assert any(c.code == "E001" for c in constats)


def test_e005_encours_superieur_montant_octroye() -> None:
    champs = _champs_contrat(encours="1500000.00", montant_octroye="1000000.00")
    constats = evaluer_regles("contrat", champs["id_contrat_source"], champs, _contexte())
    assert any(c.code == "E005" for c in constats)


def test_e008_emprunteur_inexistant() -> None:
    champs = _champs_contrat(id_emprunteur_source="EMP999999")
    constats = evaluer_regles("contrat", champs["id_contrat_source"], champs, _contexte())
    assert any(c.code == "E008" for c in constats)


def test_e012_classification_incoherente() -> None:
    champs = _champs_contrat(jours_retard="120", classification="sain")
    constats = evaluer_regles("contrat", champs["id_contrat_source"], champs, _contexte())
    assert any(c.code == "E012" for c in constats)


def test_enregistrement_conforme_ne_produit_aucun_constat() -> None:
    champs = _champs_contrat()
    constats = evaluer_regles("contrat", champs["id_contrat_source"], champs, _contexte())
    assert constats == []


# ============================= engine =============================


def test_engine_accepte_un_fichier_conforme() -> None:
    rapport = valider_fichier(
        _xml_declaration(_declaration_propre()),
        DECLARANTS_CONNUS,
        date_reference=DATE_ARRETE,
        code_declarant_attendu="BQ000001",
    )
    assert rapport.rejets == []
    assert rapport.nombre_contrats_acceptes == 1
    assert rapport.nombre_contrats_rejetes == 0
    assert rapport.taux_acceptation == pytest.approx(1.0)


def test_engine_rejette_un_contrat_avec_anomalie_bloquante() -> None:
    declaration = _declaration_propre()
    declaration.contrats[0]["encours"] = "-50000.00"
    rapport = valider_fichier(
        _xml_declaration(declaration),
        DECLARANTS_CONNUS,
        date_reference=DATE_ARRETE,
        code_declarant_attendu="BQ000001",
    )
    assert rapport.nombre_contrats_rejetes == 1
    assert any(r.code == "E004" for r in rapport.rejets)


def test_engine_accepte_avec_reserve_une_anomalie_majeure() -> None:
    declaration = _declaration_propre()
    declaration.contrats[0]["devise"] = "EUR"
    rapport = valider_fichier(
        _xml_declaration(declaration),
        DECLARANTS_CONNUS,
        date_reference=DATE_ARRETE,
        code_declarant_attendu="BQ000001",
    )
    assert rapport.nombre_contrats_reserve == 1
    assert rapport.nombre_contrats_rejetes == 0


def test_engine_rejette_tout_le_fichier_si_declarant_inconnu() -> None:
    declaration = _declaration_propre()
    declaration.code_declarant_entete = "ZZ999999"
    rapport = valider_fichier(
        _xml_declaration(declaration),
        DECLARANTS_CONNUS,
        date_reference=DATE_ARRETE,
        code_declarant_attendu="BQ000001",
    )
    assert rapport.fichier_rejete is True
    assert any(r.code == "E013" for r in rapport.rejets)


# ============================= fichiers abîmés =============================


def _valider(contenu_xml: bytes) -> RapportValidation:
    return valider_fichier(
        contenu_xml,
        DECLARANTS_CONNUS,
        date_reference=DATE_ARRETE,
        code_declarant_attendu="BQ000001",
    )


def _remplacer(contenu_xml: bytes, motif: str, remplacement: str) -> bytes:
    """Abîme un fichier : remplace la première occurrence du motif (qui doit exister)."""
    texte, nombre = re.subn(
        motif, remplacement, contenu_xml.decode("utf-8"), count=1, flags=re.DOTALL
    )
    assert nombre == 1, f"motif introuvable : {motif}"
    return texte.encode("utf-8")


@pytest.mark.parametrize(
    ("motif", "remplacement", "extrait_attendu"),
    [
        ("<devise>XOF</devise>", "", "devise"),
        ("<id_contrat_source>.*?</id_contrat_source>", "", "id_contrat_source"),
        ("<classification>sain</classification>", "", "classification"),
        ("<numero_piece>.*?</numero_piece>", "", "numero_piece"),
        ("<contrats>.*</contrats>", "", "contrats"),
        ("<ville>", "<surnom>Kader</surnom><ville>", "surnom"),
        ("<contrat>", '<contrat canal="web">', "contrat"),
    ],
)
def test_structure_cassee_rejette_le_fichier_sans_planter(
    motif: str, remplacement: str, extrait_attendu: str
) -> None:
    """Une balise manquante ou inconnue rejette le fichier, même après une autre erreur."""
    declaration = _declaration_propre()
    declaration.emprunteurs[0]["date_naissance"] = "31/02/2020"  # première erreur, sans rapport
    rapport = _valider(_remplacer(_xml_declaration(declaration), motif, remplacement))

    assert rapport.fichier_rejete is True
    assert rapport.code_declarant == "BQ000001"
    assert rapport.nombre_contrats_acceptes + rapport.nombre_contrats_reserve == 0
    assert rapport.nombre_contrats_rejetes == rapport.nombre_contrats
    message = " ".join(r.message_correction for r in rapport.rejets if r.code == "E000")
    assert extrait_attendu in message
    assert "expected" not in message.lower() and "missing" not in message.lower()


@pytest.mark.parametrize("date_arrete", ["31/07/2026", "2026-02-31", ""])
def test_date_d_arrete_illisible_rejette_le_fichier(date_arrete: str) -> None:
    contenu = _remplacer(
        _xml_declaration(_declaration_propre()),
        "<date_arrete>.*?</date_arrete>",
        f"<date_arrete>{date_arrete}</date_arrete>",
    )
    rapport = _valider(contenu)
    assert rapport.fichier_rejete is True
    assert [(r.entite, r.champ, r.code) for r in rapport.rejets] == [
        ("entete", "date_arrete", "E002")
    ]


def test_fichier_illisible_est_attribue_a_son_declarant() -> None:
    """Le rapport d'un fichier tronqué part à la bonne banque, avec un message en français."""
    rapport = _valider(_xml_declaration(_declaration_propre())[:400])
    assert rapport.fichier_rejete is True
    assert rapport.code_declarant == "BQ000001"
    assert "Vérifiez l'export" in rapport.rejets[0].message_correction


def test_doctype_refuse() -> None:
    """Une déclaration n'a pas à définir d'entités XML, qui permettent de lire d'autres fichiers."""
    contenu = _remplacer(
        _xml_declaration(_declaration_propre()),
        r"\?>",
        '?><!DOCTYPE d [<!ENTITY v SYSTEM "file:///etc/hostname">]>',
    )
    rapport = _valider(_remplacer(contenu, "<ville>.*?</ville>", "<ville>&v;</ville>"))
    assert rapport.fichier_rejete is True
    assert "DOCTYPE" in rapport.rejets[0].message_correction


def test_commentaires_xml_sans_effet() -> None:
    contenu = _remplacer(
        _xml_declaration(_declaration_propre()), "<emprunteur>", "<!-- lot 1 --><emprunteur>"
    )
    contenu = _remplacer(contenu, "<nom>Issoufou</nom>", "<nom>Issou<!-- saisie -->fou</nom>")
    rapport = _valider(contenu)
    assert rapport.rejets == []
    assert rapport.nombre_emprunteurs == 1


@pytest.mark.parametrize(
    ("champ", "valeur", "code"),
    [
        ("montant_impaye", "abc", "E003"),
        ("montant_impaye", "-5000.00", "E000"),
        ("montant_garantie", "-1.00", "E000"),
        ("montant_octroye", "1000000.555", "E000"),
        ("montant_octroye", "12345678901234567890.00", "E000"),
        ("taux_interet", "dix", "E003"),
        ("taux_interet", "1000.00", "E000"),
        ("jours_retard", "abc", "E000"),
        ("type_credit", "leasing", "E000"),
        ("date_octroi", "", "E002"),
        ("date_arrete", "2026-13-01", "E002"),
        ("devise", "FRANCS", "E000"),
        ("id_contrat_source", "C" * 51, "E000"),
    ],
)
def test_valeur_hors_schema_rejette_le_contrat_et_lui_seul(
    champ: str, valeur: str, code: str
) -> None:
    """Une valeur que la base ne saurait pas stocker est signalée, et ne bloque que son contrat."""
    declaration = _declaration_propre()
    declaration.contrats.insert(0, _champs_contrat(id_contrat_source="CNT000002"))
    declaration.contrats[0][champ] = valeur
    rapport = _valider(_xml_declaration(declaration))

    assert rapport.fichier_rejete is False
    assert (rapport.nombre_contrats_acceptes, rapport.nombre_contrats_rejetes) == (1, 1)
    trouves = [r for r in rapport.rejets if (r.champ, r.code) == (champ, code)]
    assert len(trouves) == 1
    assert trouves[0].identifiant == declaration.contrats[0]["id_contrat_source"]
    assert trouves[0].valeur_recue == valeur
    assert trouves[0].severite == "BLOQUANT"


@pytest.mark.parametrize(
    ("champ", "valeur"),
    [("sexe", "X"), ("type_piece", "PERMIS_DE_PECHE"), ("pays", "NIGER"), ("nom", "A" * 101)],
)
def test_valeur_hors_schema_rejette_l_emprunteur(champ: str, valeur: str) -> None:
    declaration = _declaration_propre()
    declaration.emprunteurs[0][champ] = valeur
    rapport = _valider(_xml_declaration(declaration))
    assert [(r.entite, r.champ, r.code) for r in rapport.rejets] == [("emprunteur", champ, "E000")]
    assert rapport.nombre_contrats_rejetes == 1


def test_une_erreur_deja_signalee_par_une_regle_n_est_pas_comptee_deux_fois() -> None:
    declaration = _declaration_propre()
    declaration.contrats[0]["encours"] = "-50000.00"
    declaration.emprunteurs[0]["telephone"] = "0612345678"
    rapport = _valider(_xml_declaration(declaration))
    assert sorted((r.champ, r.code) for r in rapport.rejets) == [
        ("encours", "E004"),
        ("telephone", "E014"),
    ]


def test_un_contrat_suit_le_rejet_de_son_emprunteur() -> None:
    """Sans fiche emprunteur valable, le contrat ne peut pas entrer en base : il est rejeté."""
    declaration = _declaration_propre()
    declaration.emprunteurs[0]["date_naissance"] = "31/02/2020"
    declaration.emprunteurs.append(_champs_emprunteur(id_emprunteur_source="EMP000002"))
    declaration.contrats.append(
        _champs_contrat(id_contrat_source="CNT000002", id_emprunteur_source="EMP000002")
    )
    rapport = _valider(_xml_declaration(declaration))

    assert (rapport.nombre_contrats_acceptes, rapport.nombre_contrats_rejetes) == (1, 1)
    assert len(rapport.rejets) == 1  # une seule cause, donc une seule ligne à corriger
    assert "1 contrat" in rapport.rejets[0].message_correction


def test_un_emprunteur_et_un_contrat_peuvent_partager_le_meme_identifiant() -> None:
    declaration = _declaration_propre()
    declaration.emprunteurs[0]["id_emprunteur_source"] = "1"
    declaration.emprunteurs[0]["telephone"] = "0612345678"
    declaration.contrats[0].update(id_contrat_source="1", id_emprunteur_source="1")
    rapport = _valider(_xml_declaration(declaration))
    assert (rapport.nombre_contrats_acceptes, rapport.nombre_contrats_reserve) == (1, 0)


@pytest.mark.integration
def test_engine_charge_uniquement_les_contrats_acceptes_en_base(db_session) -> None:
    """Un contrat accepté est chargé en base ; un contrat rejeté (bloquant) ne l'est pas."""
    db_session.add(
        Declarant(
            code_declarant="BQ000001",
            raison_sociale="Banque Alpha du Sahel",
            type_etablissement=TypeEtablissement.BANQUE,
            pays="NE",
            date_agrement=datetime.date(2010, 1, 1),
        )
    )
    db_session.commit()

    declaration = _declaration_propre()
    declaration.contrats.append(_champs_contrat(id_contrat_source="CNT000002", encours="-1000.00"))

    rapport = valider_et_charger(
        db_session,
        _xml_declaration(declaration),
        DECLARANTS_CONNUS,
        date_reference=DATE_ARRETE,
        code_declarant_attendu="BQ000001",
    )

    assert rapport.nombre_contrats_acceptes == 1
    assert rapport.nombre_contrats_rejetes == 1

    emprunteur = (
        db_session.query(Emprunteur)
        .filter_by(code_declarant="BQ000001", id_emprunteur_source="EMP000001")
        .one()
    )
    assert emprunteur.nom == "Issoufou"

    contrat_accepte = (
        db_session.query(Contrat)
        .filter_by(code_declarant="BQ000001", id_contrat_source="CNT000001")
        .one()
    )
    situation = db_session.query(Situation).filter_by(id_contrat=contrat_accepte.id).one()
    assert float(situation.encours) == pytest.approx(400000.00)

    contrat_rejete = (
        db_session.query(Contrat)
        .filter_by(code_declarant="BQ000001", id_contrat_source="CNT000002")
        .one_or_none()
    )
    assert contrat_rejete is None
