"""Validation structurelle des fichiers de déclaration via le schéma XSD.

Traduit les erreurs lxml (en anglais, cryptiques) en rejets exploitables :
un code d'anomalie, un message en français et, quand l'erreur porte sur la
valeur d'un champ, l'enregistrement concerné. Une valeur fausse ne bloque
ainsi que sa ligne, alors qu'une structure cassée rejette tout le fichier.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from lxml import etree

CHEMIN_XSD_DEFAUT = Path(__file__).resolve().parents[3] / "schemas" / "declaration_bic_v1.xsd"

#: Code d'anomalie selon la nature de la violation, puis selon le champ (E000 par défaut).
_CODES_PAR_VIOLATION: dict[str, dict[str, str]] = {
    "DATATYPE_VALID": {
        "date_naissance": "E002",
        "date_octroi": "E002",
        "date_echeance": "E002",
        "date_arrete": "E002",
        "montant_octroye": "E003",
        "encours": "E003",
        "montant_impaye": "E003",
        "taux_interet": "E003",
        "montant_garantie": "E003",
    },
    "MININCLUSIVE_VALID": {"encours": "E004"},
    "ENUMERATION_VALID": {"devise": "E006"},
    "PATTERN_VALID": {"numero_piece": "E010", "telephone": "E014"},
}

_MESSAGES_PAR_CODE: dict[str, str] = {
    "E002": (
        "La date fournie n'est pas dans un format valide (attendu : AAAA-MM-JJ) "
        "ou correspond à une date calendaire impossible."
    ),
    "E003": "Ce montant n'est pas une valeur numérique valide.",
    "E004": "L'encours ne peut pas être négatif.",
    "E006": "Devise non autorisée : seule la devise XOF est acceptée pour une déclaration UEMOA.",
    "E010": "Numéro de pièce d'identité au format invalide (ex. attendu : NE-CNI-12345678).",
    "E014": "Le numéro de téléphone ne respecte pas le format national attendu (+227XXXXXXXX).",
}

#: Messages des violations sans code dédié ; `{limite}` est la borne ou la liste du schéma.
_MESSAGES_PAR_VIOLATION: dict[str, str] = {
    "DATATYPE_VALID": "Cette valeur n'est pas du type attendu par le schéma de déclaration.",
    "ENUMERATION_VALID": "Cette valeur n'est pas autorisée. Valeurs possibles : {limite}.",
    "PATTERN_VALID": "Cette valeur ne respecte pas le format attendu ({limite}).",
    "MININCLUSIVE_VALID": "Cette valeur ne peut pas être inférieure à {limite}.",
    "MAXINCLUSIVE_VALID": "Cette valeur ne peut pas dépasser {limite}.",
    "MINLENGTH_VALID": "Ce champ est obligatoire et ne peut pas être vide.",
    "MAXLENGTH_VALID": "Cette valeur est trop longue : {limite} caractères au maximum.",
    "FRACTIONDIGITS_VALID": "Ce montant a trop de décimales : {limite} au maximum.",
    "TOTALDIGITS_VALID": "Ce montant est trop grand : {limite} chiffres au maximum.",
}

#: Violation portant sur la valeur d'un champ ; toutes les autres touchent la structure.
_MOTIF_VIOLATION_VALEUR = re.compile(r"SCHEMAV_CVC_([A-Z]+_VALID)(?:_[\d_]+)?")
_MOTIF_CHAMP = re.compile(
    r"/declaration/(?:emprunteurs|contrats)/(emprunteur|contrat)(?:\[(\d+)\])?/(\w+)"
)


@dataclass(frozen=True)
class Rejet:
    """Un rejet structurel détecté par la validation XSD."""

    ligne: int
    colonne: int
    code: str
    message: str
    #: « emprunteur » ou « contrat » si une ligne est en cause, sinon « entete » ou « fichier »
    entite: str = "fichier"
    #: position de l'enregistrement dans son bloc (1 = premier), 0 s'il ne s'agit pas d'une ligne
    rang: int = 0
    champ: str = "?"

    @property
    def bloque_le_fichier(self) -> bool:
        """Vrai si l'erreur empêche de lire le fichier, et pas seulement une de ses lignes."""
        return self.rang == 0


@lru_cache(maxsize=1)
def _charger_schema(chemin_xsd: Path = CHEMIN_XSD_DEFAUT) -> etree.XMLSchema:
    """Charge (et met en cache) le schéma XSD depuis le disque."""
    with chemin_xsd.open("rb") as f:
        doc = etree.parse(f)
    return etree.XMLSchema(doc)


def _parseur() -> etree.XMLParser:
    """Parseur pour fichiers venus de l'extérieur : ni entités, ni réseau, ni commentaires."""
    return etree.XMLParser(
        resolve_entities=False, no_network=True, remove_comments=True, remove_pis=True
    )


def _limite_du_schema(message_brut: str) -> str:
    """Extrait d'un message lxml la borne ou la liste de valeurs imposée par le schéma."""
    enumeration = re.search(r"\{(.*)\}", message_brut)
    if enumeration and "enumeration" in message_brut:
        valeurs = re.findall(r"'([^']*)'", enumeration.group(1))
        return ", ".join(valeur or "vide" for valeur in valeurs)
    citations = re.findall(r"'([^']*)'", message_brut)
    return citations[-1] if citations else "voir le schéma"


def _message_structure(erreur: etree._LogEntry) -> str:
    """Explique en français une balise manquante, inattendue ou inconnue."""
    element = re.sub(r"\[\d+\]$", "", (erreur.path or "").rsplit("/", 1)[-1])
    attendu = re.search(r"Expected is (?:one of )?\( (.*?) \)", erreur.message)
    noms = f"« {attendu.group(1)} »" if attendu else ""

    if "Missing child element" in erreur.message:
        return f"L'élément « {element} » est incomplet : il manque {noms}."
    if "This element is not expected" in erreur.message:
        precision = f" (attendu : {noms})" if noms else ""
        return (
            f"L'élément « {element} » n'est pas prévu à cet endroit{precision}. "
            "Un champ est absent, en double ou mal placé."
        )
    if erreur.type_name == "SCHEMAV_CVC_ELT_1":
        return f"Ce fichier commence par « {element} » : ce n'est pas une déclaration BIC."
    return f"L'élément « {element} » ne respecte pas la structure du schéma de déclaration."


def _traduire_erreur(erreur: etree._LogEntry) -> Rejet:
    """Traduit une entrée d'erreur lxml en `Rejet` localisé, avec code et message français."""
    position = {"ligne": erreur.line, "colonne": erreur.column or 0}
    violation = _MOTIF_VIOLATION_VALEUR.fullmatch(erreur.type_name)
    if violation is None:
        return Rejet(**position, code="E000", message=_message_structure(erreur))

    chemin = erreur.path or ""
    localisation = _MOTIF_CHAMP.fullmatch(chemin)
    champ = localisation.group(3) if localisation else chemin.rsplit("/", 1)[-1]
    nature = violation.group(1)
    code = _CODES_PAR_VIOLATION.get(nature, {}).get(champ, "E000")
    message = _MESSAGES_PAR_CODE.get(code) or _MESSAGES_PAR_VIOLATION.get(
        nature, "Cette valeur ne respecte pas le schéma de déclaration."
    ).format(limite=_limite_du_schema(erreur.message))

    if localisation is None:
        return Rejet(**position, code=code, message=message, entite="entete", champ=champ)
    return Rejet(
        **position,
        code=code,
        message=message,
        entite=localisation.group(1),
        rang=int(localisation.group(2) or 1),
        champ=champ,
    )


def lire_declaration(
    contenu_xml: bytes, chemin_xsd: Path = CHEMIN_XSD_DEFAUT
) -> tuple[etree._Element | None, list[Rejet]]:
    """Lit un fichier et le confronte au schéma : (racine, rejets), racine absente si illisible."""
    try:
        racine = etree.fromstring(contenu_xml, _parseur())
    except etree.XMLSyntaxError as erreur:
        ligne, colonne = erreur.lineno or 0, erreur.offset or 0
        message = (
            f"Le fichier n'est pas un XML lisible (ligne {ligne}, colonne {colonne}). "
            "Vérifiez l'export : fichier vide ou tronqué, balise non fermée, caractère interdit. "
            f"Détail technique : {erreur.msg}"
        )
        return None, [Rejet(ligne=ligne, colonne=colonne, code="E000", message=message)]

    if racine.getroottree().docinfo.internalDTD is not None:
        message = "Une déclaration ne doit contenir ni DOCTYPE ni entité XML : retirez-les."
        return None, [Rejet(ligne=1, colonne=0, code="E000", message=message)]

    schema = _charger_schema(chemin_xsd)
    if schema.validate(racine):
        return racine, []
    return racine, [_traduire_erreur(erreur) for erreur in schema.error_log]


def valider_structure(contenu_xml: bytes, chemin_xsd: Path = CHEMIN_XSD_DEFAUT) -> list[Rejet]:
    """Valide `contenu_xml` contre le schéma XSD et retourne la liste des rejets structurels."""
    return lire_declaration(contenu_xml, chemin_xsd)[1]
