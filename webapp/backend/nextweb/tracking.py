"""Remember model values without loading deferred attributes in __init__."""


def remember_loaded_fields(instance, names):
    deferred = instance.get_deferred_fields()
    instance._pending_originals = deferred.intersection(names)
    for name in names:
        if name not in deferred:
            setattr(instance, "_original_" + name, getattr(instance, name))


def load_originals_for_save(sender, instance, using, **kwargs):
    """Read old values once, and only when a partially loaded row is saved.

    The original EvalAI post-save hooks compare these fields to decide whether
    to update jobs, annotations and worker configuration.
    """
    missing = getattr(instance, "_pending_originals", None)
    if not missing:
        return
    prior = (
        sender.objects.using(using)
        .filter(pk=instance.pk)
        .only(*missing)
        .first()
    )
    for name in missing:
        setattr(instance, "_original_" + name, getattr(prior, name, None))
    instance._pending_originals = set()
