from base.fields import PrivateFileField


class SubmissionFileField(PrivateFileField):
    """A private file whose API links also check who is asking."""
