"""Orchestration : XML -> validation XSD -> règles métier -> décision -> chargement -> rapport."""

from __future__ import annotations

import contextlib
import datetime
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace

from lxml import etree
from sqlalchemy import select
from sqlalchemy.orm import Session

from bic.models import (
    Classification,
    Contrat,
    Emprunteur,
    Periodicite,
    Sexe,
    Situation,
    TypeCredit,
    TypeGarantie,
    TypePersonne,
    TypePiece,
)
from bic.validation.rules import REGLES, Constat, ContexteFichier, evaluer_regles
from bic.validation.xsd_validator import Rejet, lire_declaration

#: Sévérité associée à chaque code, dérivée du registre de règles métier.
_SEVERITE_PAR_CODE: dict[str, str] = {}
for _regle in REGLES:
    _SEVERITE_PAR_CODE.setdefault(_regle.code, _regle.severite)


@dataclass(frozen=True)
class RejetRapport:
    """Un rejet consolidé (structurel ou métier), prêt pour le reporting."""

    code_declarant: str
    date_arrete: datetime.date
    entite: str
    identifiant: str
    champ: str
    code: str
    severite: str
    valeur_recue: str
    message_correction: str


@dataclass
class RapportValidation:
    """Résultat de la validation (et éventuellement du chargement) d'un fichier de déclaration."""

    code_declarant: str
    date_arrete: datetime.date
    nombre_emprunteurs: int
    nombre_contrats: int
    nombre_contrats_acceptes: int
    nombre_contrats_reserve: int
    nombre_contrats_rejetes: int
    fichier_rejete: bool
    rejets: list[RejetRapport] = field(default_factory=list)

    @property
    def taux_acceptation(self) -> float:
        """Part des contrats acceptés (sans ou avec réserve) parmi les contrats du fichier."""
        if self.nombre_contrats == 0:
            return 0.0
        return (self.nombre_contrats_acceptes + self.nombre_contrats_reserve) / self.nombre_contrats


def _element_vers_champs(element: etree._Element) -> dict[str, str]:
    return {enfant.tag: (enfant.text or "") for enfant in element}


def _decision(severites: list[str]) -> str:
    if "BLOQUANT" in severites:
        return "REJETE"
    if severites:
        return "ACCEPTE_AVEC_RESERVE"
    return "ACCEPTE"


def _rejeter_fichier(
    racine: etree._Element | None,
    erreurs: list[Rejet],
    code_declarant: str | None,
    date_reference: datetime.date | None,
) -> RapportValidation:
    """Rapport d'un fichier que l'on ne peut pas lire en confiance : rien n'est accepté."""
    date_arrete = date_reference or datetime.date.today()
    nombre_emprunteurs = nombre_contrats = 0
    if racine is not None:
        nombre_emprunteurs = len(racine.findall("emprunteurs/emprunteur"))
        nombre_contrats = len(racine.findall("contrats/contrat"))
        code_declarant = code_declarant or racine.findtext("entete/code_declarant")
        with contextlib.suppress(ValueError):
            date_arrete = datetime.date.fromisoformat(racine.findtext("entete/date_arrete") or "")

    code_declarant = code_declarant or "?"
    return RapportValidation(
        code_declarant=code_declarant,
        date_arrete=date_arrete,
        nombre_emprunteurs=nombre_emprunteurs,
        nombre_contrats=nombre_contrats,
        nombre_contrats_acceptes=0,
        nombre_contrats_reserve=0,
        nombre_contrats_rejetes=nombre_contrats,
        fichier_rejete=True,
        rejets=[
            RejetRapport(
                code_declarant=code_declarant,
                date_arrete=date_arrete,
                entite=erreur.entite,
                identifiant=str(erreur.ligne),
                champ=erreur.champ,
                code=erreur.code,
                severite="BLOQUANT",
                valeur_recue="",
                message_correction=erreur.message,
            )
            for erreur in erreurs
        ],
    )


def _controler_ligne(
    entite: str,
    identifiant: str,
    champs: dict[str, str],
    contexte: ContexteFichier,
    erreurs_xsd: list[Rejet],
) -> list[Constat]:
    """Applique les règles métier à une ligne, puis y ajoute ce que seul le schéma a vu.

    Les codes E001 à E015 ont souvent été vus deux fois, par le schéma et par une règle :
    on garde alors la règle, dont le message est plus précis.
    """
    constats = evaluer_regles(entite, identifiant, champs, contexte)
    deja_signales = {(constat.champ, constat.code) for constat in constats}
    for erreur in erreurs_xsd:
        if (erreur.champ, erreur.code) in deja_signales:
            continue
        constats.append(
            Constat(
                entite=entite,
                identifiant=identifiant,
                champ=erreur.champ,
                code=erreur.code,
                severite=_SEVERITE_PAR_CODE.get(erreur.code, "BLOQUANT"),
                valeur_recue=champs.get(erreur.champ, ""),
                message_correction=erreur.message,
            )
        )
    return constats


def _valider(
    contenu_xml: bytes,
    declarants_connus: set[str],
    date_reference: datetime.date | None,
    code_declarant_attendu: str | None = None,
) -> tuple[RapportValidation, dict[str, str], list[dict[str, str]], list[dict[str, str]]]:
    """Exécute la validation XSD + règles métier, retourne le rapport et les données parsées.

    Le dictionnaire de décisions donne, pour chaque identifiant de contrat, son sort.
    """
    racine, erreurs_xsd = lire_declaration(contenu_xml)
    erreurs_fichier = [erreur for erreur in erreurs_xsd if erreur.bloque_le_fichier]
    if racine is None or erreurs_fichier:
        rapport = _rejeter_fichier(racine, erreurs_fichier, code_declarant_attendu, date_reference)
        return rapport, {}, [], []

    erreurs_par_ligne: dict[tuple[str, int], list[Rejet]] = defaultdict(list)
    for erreur in erreurs_xsd:
        erreurs_par_ligne[erreur.entite, erreur.rang].append(erreur)

    entete = _element_vers_champs(racine.find("entete"))
    # Identité réellement connue (canal de transmission) : peut différer du contenu de
    # l'en-tête si celui-ci est corrompu, ce qui est précisément ce que détecte E013.
    code_declarant_reel = code_declarant_attendu or entete["code_declarant"]
    date_arrete = datetime.date.fromisoformat(entete["date_arrete"])

    emprunteurs = [_element_vers_champs(el) for el in racine.find("emprunteurs")]
    contrats = [_element_vers_champs(el) for el in racine.find("contrats")]

    contexte = ContexteFichier(
        declarants_connus=declarants_connus,
        ids_emprunteurs_connus={e["id_emprunteur_source"] for e in emprunteurs},
        date_reference=date_reference or date_arrete,
    )

    constats = evaluer_regles("entete", code_declarant_reel, entete, contexte)
    entete_rejetee = any(constat.severite == "BLOQUANT" for constat in constats)

    # Un contrat ne peut pas entrer en base sans la fiche de son emprunteur : il suit son
    # rejet. La banque n'a qu'une cause à corriger, donc une seule ligne dans son rapport.
    contrats_par_emprunteur = Counter(c["id_emprunteur_source"] for c in contrats)
    emprunteurs_rejetes: set[str] = set()
    for rang, champs in enumerate(emprunteurs, start=1):
        id_emprunteur = champs["id_emprunteur_source"]
        erreurs = erreurs_par_ligne["emprunteur", rang]
        for constat in _controler_ligne("emprunteur", id_emprunteur, champs, contexte, erreurs):
            nombre = contrats_par_emprunteur[id_emprunteur]
            if constat.severite == "BLOQUANT":
                emprunteurs_rejetes.add(id_emprunteur)
                if nombre:
                    constat = replace(
                        constat,
                        message_correction=(
                            f"{constat.message_correction} En attendant, {nombre} "
                            f"contrat{'s' if nombre > 1 else ''} de cet emprunteur "
                            f"{'sont rejetés' if nombre > 1 else 'est rejeté'} avec sa fiche."
                        ),
                    )
            constats.append(constat)

    severites_par_contrat: dict[str, list[str]] = defaultdict(list)
    for rang, champs in enumerate(contrats, start=1):
        id_contrat = champs["id_contrat_source"]
        erreurs = erreurs_par_ligne["contrat", rang]
        constats_contrat = _controler_ligne("contrat", id_contrat, champs, contexte, erreurs)
        severites_par_contrat[id_contrat].extend(c.severite for c in constats_contrat)
        if entete_rejetee or champs["id_emprunteur_source"] in emprunteurs_rejetes:
            severites_par_contrat[id_contrat].append("BLOQUANT")
        constats.extend(constats_contrat)
        contexte.ids_contrats_vus.add(id_contrat)

    decisions = {
        id_contrat: _decision(severites) for id_contrat, severites in severites_par_contrat.items()
    }
    bilan = Counter(decisions[c["id_contrat_source"]] for c in contrats)

    rapport = RapportValidation(
        code_declarant=code_declarant_reel,
        date_arrete=date_arrete,
        nombre_emprunteurs=len(emprunteurs),
        nombre_contrats=len(contrats),
        nombre_contrats_acceptes=bilan["ACCEPTE"],
        nombre_contrats_reserve=bilan["ACCEPTE_AVEC_RESERVE"],
        nombre_contrats_rejetes=bilan["REJETE"],
        fichier_rejete=entete_rejetee,
        rejets=[
            RejetRapport(
                code_declarant=code_declarant_reel,
                date_arrete=date_arrete,
                entite=constat.entite,
                identifiant=constat.identifiant,
                champ=constat.champ,
                code=constat.code,
                severite=constat.severite,
                valeur_recue=constat.valeur_recue,
                message_correction=constat.message_correction,
            )
            for constat in constats
        ],
    )

    if entete_rejetee:
        return rapport, decisions, [], []
    return rapport, decisions, emprunteurs, contrats


def valider_fichier(
    contenu_xml: bytes,
    declarants_connus: set[str],
    date_reference: datetime.date | None = None,
    code_declarant_attendu: str | None = None,
) -> RapportValidation:
    """Valide un fichier de déclaration (XSD + règles métier) sans le charger en base.

    `code_declarant_attendu` est l'identité du déclarant connue du canal de
    transmission (ex. compte SFTP, clé API) : elle peut différer du contenu
    de l'en-tête si celui-ci est corrompu (voir E013).
    """
    rapport, _decisions, _emprunteurs, _contrats = _valider(
        contenu_xml, declarants_connus, date_reference, code_declarant_attendu
    )
    return rapport


def _get_ou_creer_emprunteur(
    session: Session, code_declarant: str, champs: dict[str, str]
) -> Emprunteur:
    existant = session.execute(
        select(Emprunteur).where(
            Emprunteur.code_declarant == code_declarant,
            Emprunteur.id_emprunteur_source == champs["id_emprunteur_source"],
        )
    ).scalar_one_or_none()
    if existant is not None:
        return existant

    emprunteur = Emprunteur(
        code_declarant=code_declarant,
        id_emprunteur_source=champs["id_emprunteur_source"],
        type_personne=TypePersonne(champs["type_personne"]),
        nom=champs["nom"] or None,
        prenom=champs["prenom"] or None,
        raison_sociale=champs["raison_sociale"] or None,
        date_naissance=datetime.date.fromisoformat(champs["date_naissance"])
        if champs["date_naissance"]
        else None,
        sexe=Sexe(champs["sexe"]) if champs["sexe"] else None,
        type_piece=TypePiece(champs["type_piece"]) if champs["type_piece"] else None,
        numero_piece=champs["numero_piece"] or None,
        nif=champs["nif"] or None,
        telephone=champs["telephone"] or None,
        ville=champs["ville"] or None,
        pays=champs["pays"],
    )
    session.add(emprunteur)
    session.flush()
    return emprunteur


def _get_ou_creer_contrat(
    session: Session, code_declarant: str, emprunteur: Emprunteur, champs: dict[str, str]
) -> Contrat:
    existant = session.execute(
        select(Contrat).where(
            Contrat.code_declarant == code_declarant,
            Contrat.id_contrat_source == champs["id_contrat_source"],
        )
    ).scalar_one_or_none()
    if existant is not None:
        return existant

    contrat = Contrat(
        code_declarant=code_declarant,
        id_contrat_source=champs["id_contrat_source"],
        id_emprunteur=emprunteur.id,
        type_credit=TypeCredit(champs["type_credit"]),
        date_octroi=datetime.date.fromisoformat(champs["date_octroi"]),
        date_echeance=datetime.date.fromisoformat(champs["date_echeance"]),
        montant_octroye=float(champs["montant_octroye"]),
        devise=champs["devise"],
        taux_interet=float(champs["taux_interet"]) if champs["taux_interet"] else None,
        periodicite=Periodicite(champs["periodicite"]) if champs["periodicite"] else None,
        type_garantie=TypeGarantie(champs["type_garantie"]) if champs["type_garantie"] else None,
        montant_garantie=float(champs["montant_garantie"]) if champs["montant_garantie"] else None,
    )
    session.add(contrat)
    session.flush()
    return contrat


def _creer_situation(session: Session, contrat: Contrat, champs: dict[str, str]) -> None:
    existante = session.execute(
        select(Situation).where(
            Situation.id_contrat == contrat.id,
            Situation.date_arrete == datetime.date.fromisoformat(champs["date_arrete"]),
        )
    ).scalar_one_or_none()
    if existante is not None:
        return

    session.add(
        Situation(
            id_contrat=contrat.id,
            date_arrete=datetime.date.fromisoformat(champs["date_arrete"]),
            encours=float(champs["encours"]),
            montant_impaye=float(champs["montant_impaye"]),
            jours_retard=int(champs["jours_retard"]),
            classification=Classification(champs["classification"]),
        )
    )


def valider_et_charger(
    session: Session,
    contenu_xml: bytes,
    declarants_connus: set[str],
    date_reference: datetime.date | None = None,
    code_declarant_attendu: str | None = None,
) -> RapportValidation:
    """Valide un fichier de déclaration et charge en base les enregistrements acceptés."""
    rapport, decisions, emprunteurs, contrats = _valider(
        contenu_xml, declarants_connus, date_reference, code_declarant_attendu
    )
    if rapport.fichier_rejete:
        return rapport

    emprunteurs_par_id = {e["id_emprunteur_source"]: e for e in emprunteurs}
    emprunteurs_charges: dict[str, Emprunteur] = {}

    for champs_contrat in contrats:
        if decisions[champs_contrat["id_contrat_source"]] == "REJETE":
            continue

        id_emp = champs_contrat["id_emprunteur_source"]
        if id_emp not in emprunteurs_charges:
            champs_emprunteur = emprunteurs_par_id.get(id_emp)
            if champs_emprunteur is None:
                continue
            emprunteurs_charges[id_emp] = _get_ou_creer_emprunteur(
                session, rapport.code_declarant, champs_emprunteur
            )

        contrat = _get_ou_creer_contrat(
            session, rapport.code_declarant, emprunteurs_charges[id_emp], champs_contrat
        )
        _creer_situation(session, contrat, champs_contrat)

    session.commit()
    return rapport
