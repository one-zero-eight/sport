from django.db import models


class FitnessTestResult(models.Model):
    student = models.ForeignKey(
        "Student",
        on_delete=models.CASCADE,
        null=False,
        blank=False,
    )

    exercise = models.ForeignKey(
        "FitnessTestExercise",
        on_delete=models.CASCADE,
        null=False,
        blank=False,
    )

    session = models.ForeignKey("FitnessTestSession", on_delete=models.CASCADE, null=False, blank=False)

    value = models.IntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "student", "exercise"], name="unique_fitness_session_result")
        ]

    def __str__(self):
        return f"{self.student} — {self.exercise}: {self.value}"
