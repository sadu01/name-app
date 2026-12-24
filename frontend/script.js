const API_URL = window.API_URL || 'http://127.0.0.1:8000';

const form = document.getElementById('blogForm');
const blogList = document.getElementById('blogList');
const tagFilter = document.getElementById('tagFilter');
const userFilter = document.getElementById('userFilter');
const messageBox = document.getElementById('message');
const refreshBtn = document.getElementById('refreshBtn');
const cancelEditBtn = document.getElementById('cancelEditBtn');
const blogIdInput = document.getElementById('blogId');
const titleInput = document.getElementById('title');
const descriptionInput = document.getElementById('description');
const cityInput = document.getElementById('city');
const emailInput = document.getElementById('email');
const authorInput = document.getElementById('author');
const formTitle = document.getElementById('formTitle');
const saveBlogBtn = document.getElementById('saveBlogBtn');
const detailsDialog = document.getElementById('blogDetailsDialog');
const detailsList = document.getElementById('detailsList');
const detailsUpdateBtn = document.getElementById('detailsUpdateBtn');
const detailsDeleteBtn = document.getElementById('detailsDeleteBtn');

let allBlogs = [];
let editingBlogId = null;
let detailsBlogId = null;
let returnToDetailsId = null;

function showMessage(message, type = 'success') {
  messageBox.textContent = message;
  messageBox.className = `message ${type}`;
}

function clearMessage() {
  messageBox.textContent = '';
  messageBox.className = 'message';
}

function messageForStatus(status, detail, fallback) {
  if (status === 409) return detail || 'The change conflicts with existing data.';
  if (status === 422) {
    if (Array.isArray(detail)) {
      return detail.map((item) => item.msg).filter(Boolean).join(' ') || 'Please check the entered values.';
    }
    return detail || 'Please check the entered values.';
  }
  return detail || fallback;
}

async function readResponse(response, fallback) {
  let data;
  try {
    data = await response.json();
  } catch {
    if (response.ok) throw new Error('The server returned an invalid response.');
    data = {};
  }
  if (!response.ok) {
    throw new Error(messageForStatus(response.status, data.detail, fallback));
  }
  return data;
}

async function apiRequest(path, options = {}) {
  const response = await fetch(`${API_URL}${path}`, options);
  return readResponse(response, 'The request could not be completed.');
}

function setDetailsPermissions() {
  detailsUpdateBtn.classList.remove('hidden');
  detailsDeleteBtn.classList.remove('hidden');
}

function getBlogFormData() {
  const selectedTags = document.querySelectorAll('input[name="tags"]:checked');
  return {
    title: titleInput.value.trim(),
    description: descriptionInput.value.trim(),
    city: cityInput.value.trim(),
    email: emailInput.value.trim(),
    author: authorInput.value.trim(),
    tag_ids: Array.from(selectedTags, (checkbox) => Number(checkbox.value)),
  };
}

function formatCreatedAt(value) {
  if (!value) return { date: 'Unavailable', time: 'Unavailable' };
  const createdAt = new Date(value);
  if (Number.isNaN(createdAt.getTime())) return { date: 'Unavailable', time: 'Unavailable' };
  return {
    date: new Intl.DateTimeFormat(undefined, {
      year: 'numeric',
      month: 'short',
      day: '2-digit',
    }).format(createdAt),
    time: new Intl.DateTimeFormat(undefined, {
      hour: '2-digit',
      minute: '2-digit',
    }).format(createdAt),
  };
}

function addText(parent, tagName, className, text) {
  const element = document.createElement(tagName);
  if (className) element.className = className;
  element.textContent = text;
  parent.append(element);
  return element;
}

function createActionButton(label, action, blogId, className) {
  const button = document.createElement('button');
  button.className = className;
  button.type = 'button';
  button.dataset.action = action;
  button.dataset.blogId = blogId;
  button.textContent = label;
  return button;
}

function renderBlogs(blogs) {
  blogList.replaceChildren();
  if (!Array.isArray(blogs)) {
    throw new Error('The blog list response was not valid.');
  }
  if (!blogs.length) {
    addText(blogList, 'div', 'empty-state', 'No blogs found yet.');
    return;
  }

  for (const blog of blogs) {
    const card = document.createElement('article');
    card.className = 'blog-card';
    const title = createActionButton(blog.title ?? '', 'view', blog.id, 'blog-title');
    title.setAttribute('aria-label', `View details for ${blog.title ?? 'blog'}`);
    card.append(title);

    const createdAt = formatCreatedAt(blog.date_created);
    const metadata = document.createElement('div');
    metadata.className = 'blog-meta';
    addText(metadata, 'p', '', `Created Date: ${createdAt.date}`);
    addText(metadata, 'p', '', `Created Time: ${createdAt.time}`);
    card.append(metadata);

    const actions = document.createElement('div');
    actions.className = 'card-actions';
    actions.append(createActionButton('View Details', 'view', blog.id, 'view-btn'));
    actions.append(
      createActionButton('Update', 'update', blog.id, 'edit-btn'),
      createActionButton('Delete', 'delete', blog.id, 'delete-btn'),
    );
    card.append(actions);
    blogList.append(card);
  }
}

function populateUserFilter() {
  const selectedUser = userFilter.value;
  const users = new Map();
  allBlogs.forEach((blog) => {
    if (blog.user_id !== null && blog.user_name) {
      users.set(String(blog.user_id), blog.user_name);
    }
  });
  userFilter.replaceChildren(new Option('All Users', 'All'));
  users.forEach((name, id) => userFilter.add(new Option(name, id)));
  userFilter.value = users.has(selectedUser) ? selectedUser : 'All';
}

function filterBlogs() {
  const selectedTag = tagFilter.value;
  const selectedUser = userFilter.value;
  renderBlogs(
    allBlogs.filter((blog) => {
      const matchesTag = selectedTag === 'All' || blog.tags?.includes(selectedTag);
      const matchesUser = selectedUser === 'All' || String(blog.user_id) === selectedUser;
      return matchesTag && matchesUser;
    }),
  );
}

async function loadBlogs() {
  try {
    const response = await fetch(`${API_URL}/blogs`);
    const blogs = await readResponse(response, 'Unable to load blogs.');
    if (!Array.isArray(blogs)) throw new Error('The blog list response was not valid.');
    allBlogs = blogs;
    populateUserFilter();
    filterBlogs();
  } catch (error) {
    showMessage(error.message, 'error');
  }
}

function setFormMode(isEditing) {
  formTitle.textContent = isEditing ? 'Update Blog' : 'Create Blog';
  saveBlogBtn.textContent = isEditing ? 'Update Blog' : 'Save Blog';
  cancelEditBtn.classList.toggle('hidden', !isEditing);
}

function resetForm() {
  form.reset();
  editingBlogId = null;
  blogIdInput.value = '';
  setFormMode(false);
}

function closeDetails() {
  if (detailsDialog.open) detailsDialog.close();
  detailsBlogId = null;
}

async function openBlogDetails(blogId) {
  try {
    const response = await fetch(`${API_URL}/blogs/${blogId}`);
    const blog = await readResponse(response, 'Unable to load blog details.');
    const createdAt = formatCreatedAt(blog.date_created);
    const fields = [
      ['Blog ID', blog.id],
      ['Blog Title', blog.title],
      ['Full Description', blog.description],
      ['Author Name', blog.author],
      ['City', blog.city],
      ['Email', blog.email],
      ['Created Date', createdAt.date],
      ['Created Time', createdAt.time],
    ];
    detailsList.replaceChildren();
    for (const [label, value] of fields) {
      addText(detailsList, 'dt', '', label);
      addText(detailsList, 'dd', '', value ?? '');
    }
    detailsBlogId = blog.id;
    setDetailsPermissions();
    if (!detailsDialog.open) detailsDialog.showModal();
  } catch (error) {
    showMessage(error.message, 'error');
  }
}

async function startEdit(blogId) {
  try {
    const response = await fetch(`${API_URL}/blogs/${blogId}`);
    const blog = await readResponse(response, 'Unable to load blog details.');
    returnToDetailsId = detailsDialog.open && detailsBlogId === blog.id ? blog.id : null;
    closeDetails();
    editingBlogId = blog.id;
    blogIdInput.value = blog.id;
    titleInput.value = blog.title ?? '';
    descriptionInput.value = blog.description ?? '';
    cityInput.value = blog.city ?? '';
    emailInput.value = blog.email ?? '';
    authorInput.value = blog.author ?? '';
    const selectedTagIds = new Set(blog.tag_ids ?? []);
    document.querySelectorAll('input[name="tags"]').forEach((checkbox) => {
      checkbox.checked = selectedTagIds.has(Number(checkbox.value));
    });
    setFormMode(true);
    clearMessage();
    window.scrollTo({ top: 0, behavior: 'smooth' });
    titleInput.focus({ preventScroll: true });
  } catch (error) {
    showMessage(error.message, 'error');
  }
}

async function deleteBlog(blogId) {
  try {
    const response = await fetch(`${API_URL}/blogs/${blogId}`);
    const blog = await readResponse(response, 'Unable to load blog details.');
    if (!window.confirm(`Delete "${blog.title}"? This action cannot be undone.`)) return;
    await apiRequest(`/blogs/${blogId}`, { method: 'DELETE' });
    if (editingBlogId === blogId) resetForm();
    if (detailsBlogId === blogId) closeDetails();
    if (returnToDetailsId === blogId) returnToDetailsId = null;
    showMessage('Blog deleted successfully.');
    await loadBlogs();
  } catch (error) {
    showMessage(error.message, 'error');
  }
}

async function saveBlog(event) {
  event.preventDefault();
  clearMessage();
  const isEditing = editingBlogId !== null;
  const path = isEditing ? `/blogs/${editingBlogId}` : '/blogs';
  saveBlogBtn.disabled = true;
  saveBlogBtn.textContent = 'Saving…';
  try {
    await apiRequest(path, {
      method: isEditing ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(getBlogFormData()),
    });
    const refreshedDetailsId = returnToDetailsId;
    returnToDetailsId = null;
    resetForm();
    showMessage(isEditing ? 'Blog updated successfully.' : 'Blog created successfully.');
    await loadBlogs();
    if (refreshedDetailsId !== null) await openBlogDetails(refreshedDetailsId);
  } catch (error) {
    showMessage(error.message, 'error');
  } finally {
    saveBlogBtn.disabled = false;
    saveBlogBtn.textContent = editingBlogId !== null ? 'Update Blog' : 'Save Blog';
  }
}

blogList.addEventListener('click', (event) => {
  const button = event.target.closest('button[data-action]');
  if (!button) return;
  const blogId = Number(button.dataset.blogId);
  if (button.dataset.action === 'view') openBlogDetails(blogId);
  if (button.dataset.action === 'update') startEdit(blogId);
  if (button.dataset.action === 'delete') deleteBlog(blogId);
});

form.addEventListener('submit', saveBlog);
tagFilter.addEventListener('change', filterBlogs);
userFilter.addEventListener('change', filterBlogs);

cancelEditBtn.addEventListener('click', async () => {
  const blogId = returnToDetailsId;
  returnToDetailsId = null;
  resetForm();
  clearMessage();
  if (blogId !== null) await openBlogDetails(blogId);
});
refreshBtn.addEventListener('click', () => {
  clearMessage();
  loadBlogs();
});
detailsUpdateBtn.addEventListener('click', () => {
  if (detailsBlogId !== null) startEdit(detailsBlogId);
});
detailsDeleteBtn.addEventListener('click', () => {
  if (detailsBlogId !== null) deleteBlog(detailsBlogId);
});
document.getElementById('closeDetailsBtn').addEventListener('click', closeDetails);
document.getElementById('closeDetailsIcon').addEventListener('click', closeDetails);
detailsDialog.addEventListener('click', (event) => {
  if (event.target === detailsDialog) closeDetails();
});
detailsDialog.addEventListener('close', () => {
  detailsBlogId = null;
});

loadBlogs();
