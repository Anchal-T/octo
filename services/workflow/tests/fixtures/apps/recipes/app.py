import sqlite3

from flask import Flask, g, redirect, render_template, request

app = Flask(__name__)
DATABASE = "/tmp/recipes.db"


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute(
            "CREATE TABLE IF NOT EXISTS recipes "
            "(id INTEGER PRIMARY KEY, title TEXT, steps TEXT, photo TEXT)"
        )
    return g.db


@app.teardown_appcontext
def close(_error):
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


@app.get("/")
def index():
    recipes = db().execute("SELECT * FROM recipes ORDER BY id DESC").fetchall()
    return render_template("index.html", recipes=recipes)


@app.route("/recipes/new", methods=["GET", "POST"])
def new():
    if request.method == "GET":
        return render_template("new.html")
    photo = request.files.get("photo")
    photo_name = photo.filename if photo else ""
    cursor = db().execute(
        "INSERT INTO recipes (title, steps) VALUES (?, ?)",
        (request.form["title"], request.form["steps"]),
    )
    db().commit()
    app.logger.info("saved recipe %s with photo %s", cursor.lastrowid, photo_name)
    return redirect(f"/recipes/{cursor.lastrowid}")


@app.get("/recipes/<int:recipe_id>")
def show(recipe_id):
    recipe = db().execute("SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone()
    if recipe is None:
        return "not found", 404
    return render_template("show.html", recipe=recipe)
