from django.db import models


class Author(models.Model):
    name = models.CharField(max_length=64)
    profile = models.OneToOneField(
        "app2.Profile", on_delete=models.CASCADE, related_name="owner"
    )


class Book(models.Model):
    title = models.CharField(max_length=128)
    author = models.ForeignKey(Author, on_delete=models.CASCADE)
    coauthor = models.ForeignKey(
        Author,
        on_delete=models.CASCADE,
        related_name="coauthored",
        related_query_name="co",
    )
    tags = models.ManyToManyField("app2.Tag", related_name="books")
    secret = models.ForeignKey(
        Author, on_delete=models.CASCADE, related_name="+"
    )
    published = models.DateTimeField(null=True)

    @property
    def author_profile(self):
        return Author.objects.get(pk=1)

    def related_author(self):
        result = Author.objects.filter(id=1).first()
        return result
