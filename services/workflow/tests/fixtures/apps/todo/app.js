const load = () => JSON.parse(localStorage.getItem('todos') || '[]');
let todos = load();

function save() {
  localStorage.setItem('todos', JSON.stringify(todos));
}

function render() {
  const list = document.getElementById('list');
  list.replaceChildren(...todos.map((todo) => {
    const item = document.createElement('div');
    item.className = todo.done ? 'item done' : 'item';
    item.textContent = todo.text;
    item.addEventListener('click', () => {
      todo.done = !todo.done;
      render();
    });
    return item;
  }));
  document.getElementById('left').textContent = `${todos.filter((todo) => !todo.done).length} left`;
}

document.getElementById('add').addEventListener('click', () => {
  const input = document.getElementById('new');
  if (!input.value.trim()) return;
  todos.push({ text: input.value.trim(), done: false });
  input.value = '';
  save();
  render();
});

render();
