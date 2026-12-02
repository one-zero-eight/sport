from django.db import models


class TrainingVisit(models.Model):
    student = models.ForeignKey(
        "Student",
        on_delete=models.CASCADE,
        related_name="training_visits",
    )
    training = models.ForeignKey(
        "Training",
        on_delete=models.CASCADE,
        related_name="visits",
    )
    visited_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "training_visit"
        verbose_name = "training visit"
        verbose_name_plural = "training visits"
        ordering = ("-visited_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["student", "training"],
                name="unique_student_training_visit",
            ),
        ]
        indexes = [
            models.Index(fields=("training", "visited_at")),
        ]

    def __str__(self):
        return f"{self.student} at {self.training} ({self.visited_at})"
