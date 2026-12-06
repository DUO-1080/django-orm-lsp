from django.db import models


class Profile(models.Model):
    bio = models.TextField()


class Tag(models.Model):
    label = models.CharField(max_length=32)
