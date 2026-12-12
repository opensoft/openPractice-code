const deactivationReasons = {
  'no_longer_a_patient': 'No longer a patient',
  'deceased': 'Deceased',
  'other': 'Other',
};

const reactivationReasons = {
  'recorded_in_error': 'Recorded in error',
  'resumed_care': 'Resumed care',
  'other': 'Other',
};

String removalRefusal(String? code) => switch (code) {
  'linked_activity' => 'Linked activity prevents hard deletion.',
  'dependency_unavailable' =>
    'The registry could not verify lifetime activity.',
  'scope_unavailable' => 'The registry could not verify what can be removed.',
  'stale_revision' => 'Removal scope changed. Review it again.',
  _ => 'The registry held this removal.',
};
