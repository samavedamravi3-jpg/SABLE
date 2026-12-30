---
name: nerdd
description: Use NERDD to predict CYP inhibition or substrate status, promiscuity, skin sensitization conformal p-values, natural-product likeness, or molecule-level summaries of metabolic sites.
---

Use `predict` with one `module` and 1–100 `molecules`. Each molecule needs a unique
`id` and a whitespace-free `smiles` string. Keep IDs consistent across modules.

The public `nerdd` service at `https://nerdd.univie.ac.at/api` receives the submitted
SMILES. Only send proprietary structures to an organization-controlled deployment.
Anonymous use has quotas. If a 403 reports an exhausted quota, stop and try a
smaller batch later. Check the provider's terms for commercial use of Skin Doctor CP,
FAME 3R and AweSOM.

## Choosing a module

| Module | Question | Molecules per SABLE job | Reported properties |
|---|---|---:|---|
| `cyplebrity` | Which CYP enzymes may it inhibit? | 50 | Five `cyp*_inhibition` scores and their maximum `cyp_inhibition_risk` |
| `cypstrate` | Which CYP enzymes may metabolize it? | 50 | Nine possible `cyp*_substrate` flags, `cyp_substrate_coverage` and `cyp_substrate_count` |
| `hitdexter3` | Is it a frequent hitter? | 50 | Six `promiscuity_*` scores and their maximum `promiscuity_risk` |
| `np_scout` | How natural-product-like is it? | 50 | `np_likeness` |
| `skin_doctor_cp` | How compatible is it with each skin sensitization class? | 25 | `skin_sensitization_p_value` and `skin_nonsensitization_p_value` |
| `fame3r` | How many metabolic sites are predicted? | 10 | `som_max_probability`, `som_mean_probability` and `som_count` |
| `awesom` | How uncertain are the metabolic site predictions? | 10 | `awesom_som_*` equivalents and `awesom_total_uncertainty` |

Queue a separate action for each module. The runtime splits larger requests,
submits each job once and polls every five seconds for up to 900 seconds. Wait for
all jobs returned by the action. Do not submit a duplicate while a job is pending.
A single job resolves to `molecular_properties`. For a split batch, inspect every
entry in `results` and report unsuccessful jobs from `failures` separately.

## Interpreting results

Preserve property names and use only recorded measurements. These model predictions
cannot establish experimental activity or safety. Compare scores within the same
endpoint. Higher `np_likeness` means more natural-product-like. A risk maximum is
available only when every component resolved. Do not rank incomplete panels by
the maximum of their available scores.

CYPstrate reports 1 for a substrate and 0 for a non-substrate. The consensus model
can abstain. Coverage counts resolved isozymes, and the substrate count requires
all nine. An omitted flag remains unknown.

Skin Doctor CP reports **conformal class p-values**. They describe compatibility
with each class, can both be high or low, and need not sum to one. Never interpret
0.7 as a 70% chance of sensitization or rank toxicity by either p-value alone.
Version 1 stored these same p-values under keys ending in `_probability`.

FAME 3R and AweSOM summarize the available per-atom probabilities. A site count
requires a valid flag for every returned atom. `awesom_total_uncertainty` is the
mean of the available per-atom total uncertainties. These summaries cannot identify
which atom is a site. Invalid or duplicate atom identities exclude the molecule.

Missing or invalid scores remain unknown. Report `exclusions` with each affected
ID, the optional provider `code` and the `reason`. For example, NP-Scout can exclude
a structure for `invalid_weight`. An entirely excluded job fails and carries its
exclusions in the job diagnostics.
